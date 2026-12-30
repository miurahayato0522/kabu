from contextlib import closing
from datetime import timedelta
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import Mock,patch
from urllib.error import HTTPError

import news_collector
from quote_check import check,receive
from system_data import stamp,encode,readonly
from system_runtime import Runtime,read_config,connect
from system_status import snapshot
from test_news import rss


class MarketRecovery(unittest.TestCase):
    def test_retry_after_restart_and_no_duplicate_success(self):
        from concurrent.futures import ThreadPoolExecutor
        from rss_schedule import poll
        collect=news_collector.collect
        fetch=Mock(side_effect=[rss(),HTTPError('url',429,'limit',{'Retry-After':'300'},None),rss()])
        with ThreadPoolExecutor(max_workers=1) as pool,closing(connect(self.c['paths']['runtime'])) as db,patch(
                'news_collector.collect',side_effect=lambda *a,**kw:collect(*a,fetcher=fetch,**kw)):
            def tick(seconds):
                at=self.now+timedelta(seconds=seconds)
                runtime=Runtime(self.c,clock=lambda:at)
                runtime.rss_pool=pool
                poll(runtime,db,at)
                if getattr(runtime,'rss_future',None):poll(runtime,db,at,finish=True)
            tick(0)
            tick(9)
            self.assertEqual(fetch.call_count,1)
            tick(10)
            tick(309)
            self.assertEqual(fetch.call_count,2)
            self.assertFalse(snapshot(self.c,self.now+timedelta(seconds=309))['news_coverage'])
            tick(310)
            self.assertEqual(fetch.call_count,3)
            self.assertEqual(fetch.call_args_list[1],fetch.call_args_list[2])
            self.assertTrue(snapshot(self.c,self.now+timedelta(seconds=310))['news_coverage'])

    def test_backoff_cap_and_http_date(self):
        from concurrent.futures import ThreadPoolExecutor
        from rss_schedule import poll
        from email.utils import format_datetime
        self.c['symbols']={'7203':'A'}
        collect=news_collector.collect
        header={'Retry-After':format_datetime(self.now+timedelta(seconds=200))}
        fetch=Mock(side_effect=[HTTPError('url',429,'limit',header,None)]+[TimeoutError() for _ in range(3)])
        with ThreadPoolExecutor(max_workers=1) as pool,closing(connect(self.c['paths']['runtime'])) as db,patch(
                'news_collector.collect',side_effect=lambda *a,**kw:collect(*a,fetcher=fetch,**kw)):
            runtime=Runtime(self.c,clock=lambda:self.now)
            runtime.rss_pool=pool
            for delay in [200,240,480,3600]:
                poll(runtime,db,self.now)
                poll(runtime,db,self.now,finish=True)
                self.now+=timedelta(seconds=delay)
                self.assertEqual(stamp(db.execute("select next_at from jobs where name='news'").fetchone()[0]),self.now)

    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.c=read_config('config/paper.json')
        self.c.update(symbols={'7203':'A','8058':'B'},topics=[],network_enabled=True,
                      dry_run=True,evening_report=False)
        self.c['paths']={k:str(Path(tmp.name)/(k+'.db')) for k in self.c['paths']}
        self.c['budget_file']=str(Path(tmp.name)/'budget.json')
        Path(self.c['budget_file']).write_text(encode(dict(ledger='cost.db',daily_usd=1,rates_per_million={})))
        self.now=stamp('2025-01-06T10:00:00+09:00')

    def test_http_partial_then_failed_then_recovery(self):
        collect=news_collector.collect
        def run(feeds,expected):
            fetch=Mock(side_effect=feeds)
            hooks={job:Mock() for job in self.c['intervals'] if job!='news'}
            with patch('news_collector.collect',side_effect=lambda *a,**kw:collect(*a,fetcher=fetch,sleep=Mock(),**kw)):
                Runtime(self.c,hooks,lambda:self.now).cycle()
            state=snapshot(self.c,self.now)
            self.assertEqual(state['jobs']['news']['status'],expected)
            self.assertEqual(state['news_coverage'],expected=='ok')
            self.assertNotIn('secret',encode(state['logs']))
            self.now+=timedelta(minutes=16)
            return state
        state=run([rss(),HTTPError('secret',503,'secret',{},None)],'partial')
        self.assertIn('503',encode(state['logs']))
        run([TimeoutError(),OSError()],'failed')
        run([rss(),rss()],'ok')
        self.assertFalse(snapshot(self.c,self.now+timedelta(minutes=15))['news_coverage'])

    def test_invalid_item_between_good_articles(self):
        bad=b'<item><title>secret</title><link>https://[bad</link></item>'
        payload=rss().replace(b'</channel>',bad+b'<item><title>b</title><link>https://example.org</link><pubDate>Fri, 18 Sep 2026 06:00:00 GMT</pubDate></item></channel>')
        path=self.c['paths']['news']
        self.assertEqual(news_collector.collect(path,{'7203':'A'},lambda _:payload),1)
        with closing(readonly(path)) as db:
            status,count,error=db.execute('select status,inserted,error from fetch_runs').fetchone()
            self.assertEqual((status,count),('partial',2))
            self.assertIn('invalid_url',error)
            self.assertNotIn('secret',error)

    def test_each_response_timestamp_in_check_and_recorder(self):
        client=Mock()
        def board(code):
            self.now+=timedelta(seconds=3)
            return dict(Symbol=code,Exchange=1,CurrentPrice=100,CurrentPriceTime=self.now.isoformat())
        client.board.side_effect=board
        result=check(self.c,client=client,clock=lambda:self.now)
        self.assertEqual(result['status'],'PASS')
        self.assertEqual(len({r['received_at'] for r in result['quotes']}),2)
        runtime=Runtime(self.c,clock=lambda:self.now)
        runtime.client=client
        runtime.price_job()
        with closing(readonly(self.c['paths']['ticks'])) as db:
            rows=db.execute('select received_at,json_extract(payload,\'$.CurrentPriceTime\') from events').fetchall()
            self.assertEqual(len(rows),2)
            self.assertTrue(all(r==p for r,p in rows))

    def test_quote_failures_and_boundary(self):
        client=Mock()
        for delta,expected in [(-1,'FUTURE_TIME'),(60,'PASS'),(61,'STALE')]:
            client.board.return_value=dict(Symbol='7203',Exchange=1,CurrentPrice=10,
                CurrentPriceTime=(self.now-timedelta(seconds=delta)).isoformat())
            self.assertEqual(receive(client,'7203',lambda:self.now)[1]['status'],expected)
        for field,expected in [('CurrentPriceTime','MISSING_TIME'),('CurrentPrice','MISSING_PRICE')]:
            client.board.return_value[field]=None
            self.assertEqual(receive(client,'7203',lambda:self.now)[1]['status'],expected)
        client.board.side_effect=TimeoutError('secret')
        row=receive(client,'7203',lambda:self.now)[1]
        self.assertEqual(row['status'],'COMMUNICATION_FAILED')
        self.assertNotIn('secret',encode(row))
