from contextlib import closing
from datetime import timedelta
from pathlib import Path
import tempfile,unittest
from unittest.mock import patch
from system_runtime import read_config,connect,rss_queries
from system_data import encode,stamp
from news_collector import connect as newsdb,feed_url
from news_quality import classify
from paper_lab import gates,ledger
from action_batch import sheet,prepare,hints


class Lab(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name)
        self.now=stamp('2025-01-06T10:00:00+09:00')
        self.at=self.now.isoformat()
        c=self.c=read_config('config/paper.json')
        c.update(symbols={'7203':'トヨタ','7201':'日産','6758':'ソニー'},topics=[
            dict(scope='industry',id='chip',query='半導体'),dict(scope='market',id='fx',query='為替')],discovery={})
        c['paths']={k:str(self.root/(k+'.db')) for k in c['paths']}
        c['budget_file']=str(self.root/'budget.json')
        with closing(connect(c['paths']['runtime'])) as db,db:
            db.execute("INSERT INTO jobs VALUES('news',?,'ok',?)",(self.at,self.at))
        with closing(newsdb(c['paths']['news'])) as db,db:
            for k,v in rss_queries(c).items():
                db.execute("INSERT INTO fetch_runs(symbol,feed_url,finished_at,status) VALUES(?,?,?,'ok')",
                           (k,feed_url(v,exact=not k.startswith('@')),self.at))

    def fail_search(self,key):
        with closing(newsdb(self.c['paths']['news'])) as db,db:
            db.execute("UPDATE fetch_runs SET status='failed' WHERE symbol=?",(key,))

    def queue(self,title,status='pending',reason=None):
        a=dict(id='a',title=title,first_seen_at=self.at,published_at=self.at,symbols=['7201'],scope_tags=['company'])
        with closing(connect(self.c['paths']['runtime'])) as db,db:
            db.execute("INSERT INTO analysis_queue VALUES ('a',?,?,?)",(encode(a),status,self.at))
            if reason:db.execute("INSERT INTO queue_exclusions VALUES('a',?,?)",(reason,self.at))
        return a

    def blocks(self,policy='scoped',links=None):return gates(self.c,self.now,policy,links)[1]

    def test_company(self):
        self.assertFalse(self.blocks())
        self.fail_search('7201')
        self.assertEqual(set(self.blocks()),{'7201'})
        self.assertEqual(set(self.blocks('strict')),set(self.c['symbols']))
        link=dict(symbol='6758',verified_at=self.at,source='fixture')
        self.assertEqual(set(self.blocks(links={'7201':[link]})),{'7201','6758'})
        link['verified_at']=(self.now+timedelta(seconds=1)).isoformat()
        self.assertEqual(set(self.blocks(links={'7201':[link]})),{'7201'})

    def test_industry(self):
        self.fail_search('@industry:chip:0')
        self.assertEqual(len(self.blocks()),3)
        with patch('paper_scope.companies',return_value=[dict(symbol='6758',relations=[dict(topic='semiconductor',state='確認済み')])]):
            self.assertEqual(set(self.blocks()),{'6758'})

    def test_market(self):
        self.fail_search('@market:fx:0')
        self.assertEqual(len(self.blocks()),3)

    def test_unrelated(self):
        self.queue('トヨタ自動車のニューイヤー駅伝出走メンバー')
        self.assertFalse(self.blocks())
        self.assertEqual(len(self.blocks('strict')),3)

    def test_quality(self):
        from news_quality import company_match,incidental
        self.assertFalse(company_match('ライク','米クラウドストライク'))
        self.assertTrue(incidental(dict(title='ソニー生命調べ お賽銭の予算')))
        self.assertTrue(incidental(dict(title='駅伝の区間配置を発表')))
        self.assertFalse(incidental(dict(title='駅伝出走メンバー発表と業績下方修正')))
        for title in ['半導体政策','資源発見','輸出規制','為替変動']:
            q=classify(dict(title=title,published_at=self.at,first_seen_at=self.at),self.c,self.now)
            self.assertIn(q['category'],('industry','macro'))

    def test_important(self):
        self.queue('日銀の政策金利')
        self.assertEqual(len(self.blocks()),3)

    def test_budget(self):
        self.queue('日産の決算')
        self.assertEqual(set(self.blocks()),{'7201'})
        self.assertEqual(self.blocks()['7201'][0]['cause'],'AI_PENDING')
        with patch('paper_scope.budget_status',return_value={'daily_remaining_usd':0}):
            self.assertEqual(self.blocks()['7201'][0]['cause'],'AI_BUDGET')
            self.assertEqual(len(self.blocks('strict')),3)

    def test_failed(self):
        self.queue('日産の決算','failed')
        self.assertEqual(self.blocks()['7201'][0]['cause'],'AI_FAILED')

    def test_duplicate(self):
        a=self.queue('日産の決算','excluded','DUPLICATE_EVENT')
        self.assertIn('7201',self.blocks())
        from system_news import NewsStore
        from paper_scope import evaluate
        news=NewsStore(coverage=[self.at]*2)
        news.items=[dict(status='ok',news_id='original',quality=[],source=dict(a,id='original'),started_at=self.at,
            available_at=self.at,first_seen_at=self.at,published_at=self.at,
            result=dict(impacts=[dict(symbol='7201',short_term='中立',importance='低')]),event_id='e')]
        self.assertEqual(evaluate(self.c,self.now,news,'scoped')[0],{})
        self.assertEqual(len(evaluate(self.c,self.now,news,'strict')[0]),3)
        news.items[0]['available_at']=(self.now+timedelta(seconds=1)).isoformat()
        self.assertIn('7201',evaluate(self.c,self.now,news,'scoped')[0])

    def test_batch(self):
        doc=sheet(self.c,self.now,'2025-01-07')
        self.assertEqual(len(doc['rows']),6)
        doc.update(reviewer='test',common_url='https://example.org/ir',common_retrieved_at=self.at)
        with self.assertRaises(ValueError):prepare(doc,self.c,self.now)
        r=doc['rows'][0]
        r.update(approved=True,kind='split',factor=0.5,ex_day=r['day'],record_day='2025-01-08',effective_day='2025-01-09')
        with self.assertRaises(ValueError):prepare(doc,self.c,self.now)
        r['correction_checked']=True
        self.assertEqual(prepare(doc,self.c,self.now)[0]['factor'],0.5)
        r['kind']='dividend'
        self.assertEqual(prepare(doc,self.c,self.now)[0]['kind'],'unsupported')
        self.assertFalse(Path(self.c['paths']['actions']).exists())

    def test_ir(self):
        rss='<rss><channel><item><title>訂正 株式分割</title><link>https://global.toyota/jp/</link></item></channel></rss>'
        self.assertTrue(hints(rss.encode())[0]['correction'])
        with self.assertRaises(ValueError):hints(b'<rss/>')

    def test_ledgers(self):
        paths={ledger(self.c,m,'scoped') for m in 'ABCD'}
        self.assertEqual(len(paths),4)
        self.assertNotIn(ledger(self.c,'D','strict'),paths)
        self.assertNotIn(Path(self.c['paths']['ledger']),paths)
