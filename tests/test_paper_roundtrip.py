"""Offline only: synthetic responses, real MA, integration, risk and ledger."""
from contextlib import closing
from datetime import timedelta
from email.utils import format_datetime
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock,patch
import exchange_calendars as xcals
import pandas as pd
from system_runtime import Runtime,read_config,connect
from system_data import stamp,encode
from corporate_actions import import_confirmations
from system_paper import report,live_marks
from test_operations import response
from test_news import rss
from e2e_preflight import execution
import news_collector


class RoundTrip(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root=Path(tmp.name)
        c=self.c=read_config('config/paper.json')
        c.update(symbols={'7203':'トヨタ'},topics=[],network_enabled=True,dry_run=False,
                 discovery={},evening_report=False,official_documents=[],refresh_yahoo=True,
                 chart={'strategy':'ma'},initial_cash=100000,
                 costs=dict(fee=0,slippage_bps=5,spread_bps=0))
        c['paths']={k:str(root/(k+'.db')) for k in c['paths']}
        c['budget_file']=str(root/'budget.json')
        Path(c['budget_file']).write_text(encode(dict(ledger='cost.db',daily_usd=1,
            rates_per_million={c['llm']:[1,1]})),encoding='utf-8')
        self.days=xcals.get_calendar('XTKS',start='2025-01-01',end='2025-06-01').sessions
        self.now=stamp(str(self.days[40].date())+'T10:00:00+09:00')

    def test_buy_sell_restore(self):
        c=self.c
        collect=news_collector.collect
        def news(runtime,db):
            feed=rss('トヨタ 営業利益予想を上方修正',format_datetime(self.now))
            self.assertEqual(collect(c['paths']['news'],c['symbols'],lambda url:feed),0)
        def frame(*args):
            values=[100]*39+[101,98][:day-39]
            return pd.DataFrame(dict(Open=values,High=values,Low=values,Close=values,
                Volume=10000,Dividends=0,**{'Stock Splits':0}),index=pd.DatetimeIndex(
                    [d.date() for d in self.days[:day]],tz='Asia/Tokyo'))
        client=Mock()
        client.board.side_effect=lambda code:dict(Symbol=code,Exchange=1,CurrentPrice=price,
                                                  CurrentPriceTime=self.now.isoformat())
        llm=Mock(return_value=response())
        hooks=dict(news=news,llm=llm)
        ledger=c['paths']['ledger']
        from paper_lab import advance
        labroot=Path(ledger).parent
        isolated=patch('paper_lab.ROOT',labroot)
        isolated.start()
        self.addCleanup(isolated.stop)
        with patch.dict('os.environ',OPENAI_API_KEY='fake',KABU_API_PASSWORD='fake'),patch(
            'kabu_collector.KabuClient',return_value=client),patch('yahoo_history.fetch_frame',side_effect=frame),patch(
            'yahoo_history.datetime') as dt,patch('daily_updates.datetime') as dd,patch(
            'news_ai.now',side_effect=lambda:self.now.isoformat()),patch('news_collector.now',side_effect=lambda:self.now.isoformat()):
            from datetime import datetime
            dd.fromisoformat=datetime.fromisoformat
            dt.now.side_effect=dd.now.side_effect=lambda tz:self.now
            for day,price,side in [(40,101,'BUY'),(41,110,'SELL')]:
                self.now=stamp(str(self.days[day].date())+'T10:00:00+09:00')
                import_confirmations(c['paths']['actions'],[dict(symbol='7203',day=str(self.now.date()),
                    verified_at=self.now.isoformat(),kind='none',factor=1,evidence='isolated fixture')])
                for i in range(3):
                    Runtime(c,hooks,lambda:self.now).cycle()
                    for m in ('A','C'):
                        trial=advance(c,m,'scoped',{},None,self.now)
                        if i==1:self.assertEqual(trial['fills'][0]['side'],side)
                        if day==41 and i==2:self.assertAlmostEqual(trial['realized'],889.45)
                    if day==40:
                        # Inject a failure only in the independent strict ledger before fill.
                        from paper_lab import gates
                        news,blocks,good=gates(c,self.now,'strict',{})
                        if i==1:blocks={'7203':[dict(cause='RSS_failed')]}
                        with patch('paper_lab.gates',return_value=(news,blocks,good)):
                            strict=advance(c,'C','strict',{},None,self.now)
                        self.assertFalse(strict['fills'])
                        self.assertEqual(bool(strict['pending']),i!=1)
                    record=report(ledger)[-1]
                    self.assertEqual(record['kind'],'STEP',record)
                    if i==0:
                        self.assertEqual(record['pending'][0]['action'],side)
                        self.assertTrue(any(v.startswith('event:') for v in record['pending'][0]['prediction']['refs']))
                    if i==1:self.assertEqual(record['fills'][0]['side'],side)
                    if i==2:self.assertFalse(record['orders'])
                    self.now+=timedelta(seconds=61)
                if day==40:
                    self.assertEqual(record['positions']['72030'],100)
                    self.assertAlmostEqual(record['cash'],89894.95)
                    self.assertAlmostEqual(record['unrealized'],-5.05)
        self.assertGreater(llm.call_count,0)
        self.assertEqual(record['positions']['72030'],0)
        self.assertAlmostEqual(record['realized'],889.45)
        self.assertAlmostEqual(record['cash'],100889.45)
        self.assertEqual(record['unrealized'],0)
        self.assertEqual(sum(len(x['fills']) for x in report(ledger)),2)
        self.assertEqual(execution(ledger,self.now)['decisions'][0]['action'],'SELL')
        print('OFFLINE 100 shares 101 -> 110 / realized +889.45 / cash 100889.45 / held 0')
        from action_candidates import report as observations
        self.assertEqual(len(observations(Path(c['paths']['actions']).with_suffix('.observations.sqlite3'))),2)
        from kabu_collector import Recorder
        with closing(Recorder(Path(c['paths']['ticks']),'production')) as recorder:
            recorder.write('disconnected',{},received_at=(self.now-timedelta(seconds=60)).isoformat())
        with self.assertRaisesRegex(ValueError,'disconnected'):
            live_marks(c['paths']['ticks'],['72030'],self.now-timedelta(seconds=59))
