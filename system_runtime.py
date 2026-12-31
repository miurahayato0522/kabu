"""Single-process scheduled paper operations. Paid analysis is explicitly opt-in."""
from contextlib import closing, contextmanager
from datetime import datetime,timedelta,timezone
import json
import os
from pathlib import Path
import sqlite3
import time
from system_data import encode,digest,stamp,provider,JST
from system_budget import DailyBudget,BudgetError

ROOT=Path(__file__).resolve().parent


def read_config(path):
    path=Path(path).resolve()
    c=json.loads(path.read_text(encoding='utf-8-sig'))
    if c.get('mode')!='paper' or type(c.get('dry_run')) is not bool or type(c.get('network_enabled')) is not bool:
        raise ValueError('Only paper mode with explicit dry_run/network_enabled is supported')
    if not c['symbols'] or any(len(s)!=4 or not s.isalnum() or not s.isascii() for s in c['symbols']):
        raise ValueError('Invalid watch symbols')
    for name,seconds in c['intervals'].items():
        if name not in ('news','analysis','prices','daily','paper','documents') or type(seconds) is not int or seconds<30:
            raise ValueError('Job intervals must be integer seconds >=30')
    if set(c['intervals'])!={'news','analysis','prices','daily','paper','documents'}:
        raise ValueError('All job intervals required')
    if not 1<=c['analysis_limit']<=20:
        raise ValueError('Analysis limit must be 1..20')
    if c['chart']['strategy'] not in ('ma','lightgbm'):
        raise ValueError('Unsupported chart strategy')
    if type(c.get('evening_report',False)) is not bool:
        raise ValueError('evening_report must be a boolean')
    age=c.get('analysis_max_age_hours',24)
    if type(age) not in (int,float) or not 0<age<=168:
        raise ValueError('analysis_max_age_hours must be >0 and <=168')
    for topic in c['topics']:
        queries=topic.get('queries',[topic.get('query')])
        if topic.get('scope') not in ('market','industry') or not topic.get('id') or not isinstance(queries,list) or not queries or not all(isinstance(q,str) and q.strip() for q in queries):
            raise ValueError('Each topic needs scope/id and nonempty queries or query')
    base=(path.parent/c.get('base_dir','..')).resolve()
    for k,value in c['paths'].items():
        c['paths'][k]=str((base/value).resolve())
    if len(set(c['paths'].values()))!=len(c['paths']):
        raise ValueError('Each database/stop path must be separate')
    for start,end in c['trading_hours']:
        if datetime.strptime(start,'%H:%M')>=datetime.strptime(end,'%H:%M'):
            raise ValueError('Trading windows must be ordered HH:MM intervals')
    if c['chart'].get('model'):
        c['chart']['model']=str((base/c['chart']['model']).resolve())
    c['budget_file']=str((base/c['budget_file']).resolve())
    if c.get('discovery'):
        c['_base_dir']=str(base)
        from news_discovery import settings
        settings(c)
    return c


@contextmanager
def process_lock(path):
    Path(path).parent.mkdir(parents=True,exist_ok=True)
    f=open(path,'a+b')
    try:
        if f.tell()==0:
            f.write(b'0');f.flush()
        f.seek(0)
        if os.name=='nt':
            import msvcrt
            msvcrt.locking(f.fileno(),msvcrt.LK_NBLCK,1)
        else:
            import fcntl
            fcntl.flock(f,fcntl.LOCK_EX|fcntl.LOCK_NB)
        yield
    finally:
        f.close()  # OS releases the lock on normal exit and process death.


def connect(path):
    Path(path).parent.mkdir(parents=True,exist_ok=True)
    db=sqlite3.connect(path)
    db.executescript('''CREATE TABLE IF NOT EXISTS jobs(name TEXT PRIMARY KEY,next_at TEXT,status TEXT,finished_at TEXT);
        CREATE TABLE IF NOT EXISTS logs(id INTEGER PRIMARY KEY,at TEXT,job TEXT,status TEXT,detail TEXT);
        CREATE TABLE IF NOT EXISTS analysis_queue(id TEXT PRIMARY KEY,payload TEXT,status TEXT,updated_at TEXT);
        CREATE TABLE IF NOT EXISTS queue_exclusions(id TEXT PRIMARY KEY,reason TEXT,at TEXT);
        CREATE TABLE IF NOT EXISTS document_jobs(url TEXT PRIMARY KEY,status TEXT);
        CREATE TABLE IF NOT EXISTS runtime_meta(key TEXT PRIMARY KEY,value TEXT);''')
    db.commit()
    return db


def rss_queries(c):
    queries=dict(c['symbols'])
    for topic in c['topics']:
        # Legacy space-separated keyword lists were incorrectly quoted as one phrase.
        terms=topic.get('queries') or [' OR '.join(topic['query'].split())]
        if not isinstance(terms,list) or not all(isinstance(q,str) and q.strip() for q in terms):
            raise ValueError('Topic queries must be a nonempty list of searches')
        for i,query in enumerate(terms):
            queries['@'+topic['scope']+':'+topic['id']+':'+str(i)]=query
    return queries


def collect_topics(c,queries=None):
    from news_collector import collect,connect as news_connect
    queries=queries or rss_queries(c)
    with closing(news_connect(c['paths']['news'])) as db,db:
        db.execute('CREATE TABLE IF NOT EXISTS query_scopes(query_key TEXT PRIMARY KEY,scope TEXT,query TEXT)')
        for key,q in queries.items():
            scope=key[1:].split(':')[0] if key.startswith('@') else 'company'
            db.execute('INSERT OR REPLACE INTO query_scopes VALUES (?,?,?)',(key,scope,q))
    runs=[]
    failures=collect(c['paths']['news'],queries,results=runs)
    complete=sum(r['status']=='ok' for r in runs)
    usable=any(r['status']!='failed' for r in runs)
    status='ok' if not failures and complete==len(queries) else ('partial' if usable else 'failed')
    return dict(status=status,expected=len(queries),complete=complete,
                issues=[r for r in runs if r['status']!='ok'])


def candidates(c,now):
    from news_triage import snapshot,RULES
    from news_documents import snapshot as documents
    from news_ai import headline
    rows=snapshot(c['paths']['news'],now.isoformat()) if Path(c['paths']['news']).is_file() else []
    by_url={r['url']:r for r in rows}
    if Path(c['paths']['documents']).is_file():
        for r in documents(c['paths']['documents']):
            if all(not r.get(k) or stamp(r[k])<=now for k in ('first_seen_at','observed_at','body_received_at')):
                by_url[r['url']]=r
    groups={}
    for r in by_url.values():
        if not r.get('first_seen_at') or not 0<=(now-stamp(r['first_seen_at'])).total_seconds()<=7*86400:
            continue
        text=r['title']+' '+r.get('body','')
        important=any(word in text for words in RULES.values() for word in words) or any(word in text for word in c['market_keywords'])
        if not important and not any(w in text for w in ('資源発見','資源を発見','半導体政策')):
            continue
        scopes=[s for s in r['symbols'] if s.startswith('@')]
        symbols=sorted(set(r['symbols']) & set(c['symbols']))
        if scopes:
            symbols=sorted(c['symbols'])  # AI must prove relation; macro does not imply direct impact.
        if not symbols:
            continue
        r=dict(r,matched_codes=sorted(set(r['symbols']) & set(c['symbols'])),symbols=symbols,scope_tags=scopes or ['company'],analyze_impact=True)
        key=digest([headline(r),r.get('body'),r.get('published_at'),r.get('publisher')])
        if key in groups:
            groups[key]['symbols']=sorted(set(groups[key]['symbols'])|set(symbols))
            for field in ('scope_tags','matched_codes'):
                groups[key][field]=sorted(set(groups[key][field]+r[field]))
        else:
            groups[key]=r
    return [groups[k] for k in sorted(groups)]


class Runtime:
    def __init__(self,c,hooks=None,clock=None):
        self.c,self.hooks=c,hooks or {}
        self.clock=clock or (lambda:datetime.now(timezone.utc))
        self.client=None
        self.password_rejected=False

    def log(self,db,job,status,detail):
        db.execute('INSERT INTO logs(at,job,status,detail) VALUES (?,?,?,?)',
                   (self.clock().isoformat(),job,status,detail))
        db.commit()
        print(job,status,detail,flush=True)

    def trading_time(self,now):
        import exchange_calendars as xcals
        day=now.astimezone(JST).date()
        cal=xcals.get_calendar('XTKS',start=str(day-timedelta(days=10)),end=str(day+timedelta(days=10)))
        return str(day) in {str(d.date()) for d in cal.sessions} and any(a<=now.astimezone(JST).strftime('%H:%M')<=b for a,b in self.c['trading_hours'])

    def _login_prices(self,previous=None):
        from quote_check import login,QuoteFailure
        if self.password_rejected:
            raise QuoteFailure('PASSWORD_MISMATCH: KABU_API_PASSWORDを確認し、Botを再起動してください。再送停止中')
        self.client,info=login(self.c)
        if self.client is None:
            self.password_rejected=info.get('reason')=='PASSWORD_MISMATCH'
            if previous is not None:info['previous']=previous
            raise QuoteFailure(encode(info))

    def price_job(self):
        from kabu_collector import Recorder
        from quote_check import receive,QuoteFailure
        reused=self.client is not None
        if self.client is None:
            self._login_prices()
        recorder=Recorder(Path(self.c['paths']['ticks']),'production')
        try:
            for symbol in self.c['symbols']:
                quote,row=receive(self.client,symbol,self.clock)
                if reused and row.get('reason')=='TOKEN_INVALID' and row.get('http_status') in (401,403):
                    reused=False
                    self.client=None
                    self._login_prices(row)
                    quote,row=receive(self.client,symbol,self.clock)
                if row['status']!='PASS':
                    raise QuoteFailure(encode(row))
                recorder.write('snapshot',quote,received_at=row['received_at'])
        except Exception:
            self.client=None  # Reauthenticate on the next scheduled attempt, without logging secrets.
            raise
        finally:
            recorder.close()

    def daily_job(self):
        if not self.c.get('refresh_yahoo',False):
            return dict(status='disabled',symbols=[])
        from daily_updates import update
        return update(self.c,self.clock())

    def document_job(self,db):
        for item in self.c.get('official_documents',[]):
            if db.execute('SELECT 1 FROM document_jobs WHERE url=?',(item['url'],)).fetchone():
                continue
            db.execute('INSERT INTO document_jobs VALUES (?,?)',(item['url'],'started'));db.commit()
            try:
                if item['type']=='toyota_html':
                    from news_ir import collect
                    collect(item['url'],Path(self.c['paths']['documents']),Path(self.c['paths']['html_archive']))
                elif item['type']=='official_pdf':
                    from news_pdf import archive_fetch
                    archive_fetch(item['url'],Path(self.c['paths']['documents']),Path(self.c['paths']['pdf_archive']),item['symbol'],item['title'],item['pages'])
                else:
                    raise ValueError('Only explicitly configured supported official documents may be fetched')
                db.execute('UPDATE document_jobs SET status=? WHERE url=?',('ok',item['url']));db.commit()
            except Exception:
                db.execute('UPDATE document_jobs SET status=? WHERE url=?',('failed',item['url']));db.commit()
                raise

    def analysis_job(self,db):
        from news_ai import analyze,open_cache,call_openai
        from system_queue import refresh_queue
        selected=candidates(self.c,self.clock())
        pending=refresh_queue(db,selected,self.c,self.clock())
        if self.c['dry_run'] or not self.c['network_enabled']:
            self.log(db,'analysis','DRY_RUN',f'{len(pending)} pending; paid API not called')
            return
        key=os.environ.get('OPENAI_API_KEY')
        if not key:
            raise ValueError('OPENAI_API_KEY is not set')
        budget=DailyBudget(self.c['budget_file'],clock=self.clock)
        budget.rates(self.c['llm'])  # Configuration errors occur before claiming any article.
        with closing(open_cache(Path(self.c['paths']['ai']))) as cache:
            for ident,raw in pending[:self.c['analysis_limit']]:
                db.execute('UPDATE analysis_queue SET status=?,updated_at=? WHERE id=?',('started',self.clock().isoformat(),ident));db.commit()
                try:
                    status=analyze(cache,json.loads(raw),self.c['symbols'],key,self.c['llm'],
                                   caller=self.hooks.get('llm',call_openai),budget=budget)
                except BudgetError:
                    db.execute('UPDATE analysis_queue SET status=? WHERE id=?',('pending',ident));db.commit()
                    raise
                db.execute('UPDATE analysis_queue SET status=?,updated_at=? WHERE id=?',
                           ('ok' if status in ('ok','cached:ok') else 'failed',self.clock().isoformat(),ident));db.commit()
                if status not in ('ok','cached:ok'):
                    raise ValueError('News analysis failed; remaining sends stopped')

    def paper_job(self,db):
        from system_news import NewsStore
        from system_strategy import MovingAverage
        from system_integration import BusinessImpactStrategy
        from system_backtest import Account
        from system_risk import RiskLimits
        from system_paper import step
        from corporate_actions import ConfirmedActions
        now=self.clock()
        price_health=db.execute("SELECT status,finished_at FROM jobs WHERE name='prices'").fetchone()
        if not price_health or price_health[0]!='ok' or not price_health[1] or not 0<=(now-stamp(price_health[1])).total_seconds()<=self.c['intervals']['prices']*2:
            raise ValueError('Price collection failed/missing/stale; paper account paused')
        last=db.execute("SELECT status,finished_at FROM jobs WHERE name='news'").fetchone()
        pending=db.execute("""SELECT count(*) FROM analysis_queue q WHERE
            (status NOT IN ('ok','excluded') OR (status='excluded' AND NOT EXISTS
            (SELECT 1 FROM queue_exclusions e WHERE e.id=q.id AND e.reason IN ('old_published_at','old_first_seen_at'))))
            AND updated_at>=?""",
                           ((now-timedelta(days=7)).isoformat(),)).fetchone()[0]
        healthy=bool(last and last[0]=='ok' and last[1] and 0<=(now-stamp(last[1])).total_seconds()<=self.c['intervals']['news']*2 and not pending)
        coverage=[last[1],now.isoformat()] if healthy else None
        news=NewsStore(self.c['paths']['ai'] if Path(self.c['paths']['ai']).is_file() else None,coverage)
        news.coverage_policy='runtime-last-successful-poll-v1'
        chart=MovingAverage()
        if self.c['chart']['strategy']=='lightgbm':
            from system_model import ReturnModel
            chart=ReturnModel(self.c['chart']['model'],self.c['chart'].get('threshold',0))
        strategy=BusinessImpactStrategy(chart,news,self.c['integration'])
        account=Account(self.c['initial_cash'],RiskLimits(**self.c['risk']),**self.c['costs'])
        return step(self.c['paths']['ledger'],provider(self.c['paths']['prices']).bars(list(self.c['symbols'])),
                    self.c['paths']['ticks'],strategy,account,now,
                    stop_new=Path(self.c['paths']['stop_new']).exists() or not healthy,
                    actions=ConfirmedActions(self.c['paths']['actions']),daily_once=True)

    def cycle(self):
        with closing(connect(self.c['paths']['runtime'])) as db:
            configuration=digest(self.c)
            old=db.execute("SELECT value FROM runtime_meta WHERE key='config_hash'").fetchone()
            if old and old[0]!=configuration:
                db.execute('UPDATE jobs SET next_at=?',(self.clock().isoformat(),))
            db.execute("INSERT OR REPLACE INTO runtime_meta VALUES ('config_hash',?)",(configuration,));db.commit()
            heartbeat=db.execute("SELECT value FROM runtime_meta WHERE key='heartbeat'").fetchone()
            if not heartbeat or (self.clock()-stamp(heartbeat[0])).total_seconds()>=30:
                db.execute("INSERT OR REPLACE INTO runtime_meta VALUES ('heartbeat',?)",(self.clock().isoformat(),));db.commit()
            for name in ('news','documents','daily','prices','analysis','paper'):
                now=self.clock()
                if name=='news' and getattr(self,'rss_pool',None) and self.c['network_enabled']:
                    from rss_schedule import poll
                    poll(self,db,now)
                    continue
                row=db.execute('SELECT next_at FROM jobs WHERE name=?',(name,)).fetchone()
                local=now.astimezone(JST)
                evening_daily=(name=='daily' and local.hour>=16 and db.execute("SELECT value FROM runtime_meta WHERE key='evening_daily_attempt'").fetchone()!=(str(local.date()),))
                if row and stamp(row[0])>now and not evening_daily:
                    continue
                if name in ('prices','paper') and not self.trading_time(now):
                    continue
                interval=self.c['intervals'][name]
                db.execute('INSERT OR REPLACE INTO jobs VALUES (?,?,?,?)',
                           (name,(now+timedelta(seconds=interval)).isoformat(),'started',None));db.commit()
                if evening_daily:
                    db.execute("INSERT OR REPLACE INTO runtime_meta VALUES ('evening_daily_attempt',?)",(str(local.date()),));db.commit()
                try:
                    outcome=None
                    if name in self.hooks:
                        self.hooks[name](self,db)
                    elif name in ('news','documents','daily','prices') and not self.c['network_enabled']:
                        self.log(db,name,'OFFLINE','network disabled')
                        if name=='news':
                            raise ValueError('News coverage unavailable in offline mode')
                    elif name=='news': outcome=collect_topics(self.c)
                    elif name=='documents': self.document_job(db)
                    elif name=='daily': outcome=self.daily_job()
                    elif name=='prices': self.price_job()
                    elif name=='analysis': self.analysis_job(db)
                    elif name=='paper': outcome=self.paper_job(db)
                    if name=='analysis' and self.c.get('discovery',{}).get('enabled',False):
                        from news_discovery import process
                        discovery=process(self.c,self.clock(),caller=self.hooks.get('discovery_llm'),clock=self.clock)
                        self.log(db,'discovery','DRY_RUN' if self.c['dry_run'] else 'completed',
                                 f"candidates={discovery['candidates']} api_calls={discovery['api_calls']}")
                    status,detail='ok','completed'
                    if name in ('news','daily') and outcome is not None:
                        status,detail=outcome['status'],encode(outcome)
                    elif name=='paper' and outcome is not None:
                        detail=encode(dict(orders=len(outcome['orders']),fills=len(outcome['fills']),
                            decisions=len(outcome['decisions']),pending=len(outcome['pending']),
                            result='executed' if outcome['fills'] else ('new_buys_blocked' if outcome.get('new_buys_blocked') else
                                ('orders_rejected' if outcome['orders'] else ('waiting_next_quote' if outcome['pending'] else 'no_signal')))))
                    elif name=='analysis' and self.c['dry_run']:
                        detail='DRY_RUN; paid API not called'
                    elif name in ('daily','prices','documents') and not self.c['network_enabled']:
                        status,detail='offline','network disabled'
                except Exception as exc:
                    status,detail='failed',type(exc).__name__
                    from quote_check import QuoteFailure
                    if isinstance(exc,QuoteFailure):detail=str(exc)
                    # Do not log arbitrary exception bodies, which may contain credentials/URLs.
                    if isinstance(exc,BudgetError):
                        detail='budget_limit_or_unresolved_reservation'
                    elif name=='paper' and isinstance(exc,ValueError):
                        detail=str(exc)
                    db.execute('UPDATE jobs SET next_at=? WHERE name=?',
                               ((self.clock()+timedelta(seconds=max(interval,300))).isoformat(),name))
                    if name=='paper':
                        from system_paper import record_error
                        record_error(self.c['paths']['ledger'],detail)
                db.execute('UPDATE jobs SET status=?,finished_at=? WHERE name=?',(status,self.clock().isoformat(),name))
                if name=='daily' and status=='ok' and self.c['network_enabled'] and local.hour>=16:
                    db.execute("INSERT OR REPLACE INTO runtime_meta VALUES ('evening_daily',?)",(str(local.date()),))
                self.log(db,name,status,detail)
            if self.c.get('evening_report',False):
                from system_evening import auto_report
                auto_report(self.c,db,self.clock())


def run_config(path,once=False):
    c=read_config(path)
    from concurrent.futures import ThreadPoolExecutor
    with process_lock(c['paths']['runtime']+'.lock'), ThreadPoolExecutor(max_workers=1) as pool:
        runtime=Runtime(c)
        runtime.rss_pool=pool
        print('PAPER ONLY / DRY_RUN='+str(c['dry_run'])+' / Ctrl+C to stop',flush=True)
        try:
            while True:
                runtime.cycle()
                if once:
                    if getattr(runtime,'rss_future',None):
                        from rss_schedule import poll
                        with closing(connect(c['paths']['runtime'])) as db:
                            poll(runtime,db,runtime.clock(),finish=True)
                    return
                time.sleep(1)
        except KeyboardInterrupt:
            print('Stopped; state saved. Restart with the same config.')
