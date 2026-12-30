"""Single outstanding RSS request. Only the main loop writes scheduler state."""
import json
from datetime import timedelta,datetime,timezone
from system_data import stamp,encode,digest


def later(now,seconds):
    try:return now+timedelta(seconds=seconds)
    except OverflowError:return datetime.max.replace(tzinfo=timezone.utc)


def poll(runtime,db,now,finish=False):
    from system_runtime import rss_queries,collect_topics
    c=runtime.c
    interval=c['intervals']['news']
    future=getattr(runtime,'rss_future',None)
    if future and not finish and not future.done():return
    if not future and getattr(runtime,'rss_due',now)>now:return
    queries=rss_queries(c)
    row=db.execute("SELECT value FROM runtime_meta WHERE key='rss_schedule'").fetchone()
    state=json.loads(row[0]) if row else dict(feeds={},gate=now.isoformat())
    feeds=state['feeds']
    for key,query in queries.items():
        if feeds.get(key,{}).get('hash')!=digest(query):
            feeds[key]=dict(hash=digest(query),due=now.isoformat(),attempt=0,status='waiting',success=None)
    active={key:feeds[key] for key in queries}
    gate=stamp(state['gate'])
    if future:
        key=runtime.rss_key
        try:result=future.result()
        except Exception as exc:
            result=dict(status='failed',issues=[dict(detail=dict(error=type(exc).__name__))])
        runtime.rss_future=None
        now=runtime.clock()
        f=feeds[key]
        f['status']=result['status']
        detail=result['issues'][0]['detail'] if result['issues'] else {}
        f['detail']=detail
        gate=max(gate,later(now,10))
        if result['status']=='ok':
            f.update(success=now.isoformat(),attempt=0,due=later(now,interval).isoformat())
        else:
            attempt=f['attempt']+1
            delay=min(3600,120*2**min(attempt-1,5))
            if attempt>=4:
                delay=max(delay,interval,3600)
                attempt=0
            due=max(later(now,delay),later(now,detail.get('retry_seconds',0)))
            if 'retry_date' in detail:due=max(due,stamp(detail['retry_date']))
            f.update(attempt=attempt,due=due.isoformat())
            if detail.get('http_status')==429 or 'retry_date' in detail or 'retry_seconds' in detail:
                gate=max(gate,due)
            runtime.log(db,'rss','incomplete',encode(dict(key=key,next_at=f['due'],detail=detail)))
    key=min(active,key=lambda k:stamp(active[k]['due']))
    due=max(gate,stamp(active[key]['due']))
    launch=not future and not finish and due<=now
    if launch:
        # Reserve the slot before dispatch so a restart cannot replay it immediately.
        gate=later(now,10)
        active[key]['due']=later(now,120).isoformat()
        due=max(gate,min(stamp(f['due']) for f in active.values()))
    state['gate']=gate.isoformat()
    good=[stamp(f['success']) for f in active.values() if f['status']=='ok' and
          0<=(now-stamp(f['success'])).total_seconds()<=2*interval]
    status='ok' if len(good)==len(active) else ('partial' if good or any(f['status']=='partial' for f in active.values()) else 'failed')
    # Oldest success controls freshness even during a long provider cooldown.
    finished=min(good).isoformat() if status=='ok' else now.isoformat()
    with db:
        db.execute("INSERT OR REPLACE INTO runtime_meta VALUES ('rss_schedule',?)",(encode(state),))
        db.execute("INSERT OR REPLACE INTO jobs VALUES ('news',?,?,?)",(due.isoformat(),status,finished))
    runtime.rss_due=due
    if future:
        runtime.log(db,'news',status,encode(dict(fresh=len(good),total=len(active),next_at=due.isoformat())))
    if launch:
        runtime.rss_key=key
        runtime.rss_future=runtime.rss_pool.submit(collect_topics,c,{key:queries[key]})
