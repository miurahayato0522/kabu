"""Read-only news gates for independent paper accounts."""
from collections import defaultdict
from pathlib import Path
import json
from system_data import stamp,digest
from system_status import rows
from system_runtime import rss_queries,candidates
from news_quality import classify,event_cluster,incidental
from system_queue import queue_id,budget_status
from company_graph import companies,local_topics
from news_discovery import settings
from news_collector import feed_url


def evaluate(c,now,news,policy,links=None):
    if policy not in ('strict','scoped') or c['mode']!='paper':
        raise ValueError('paper policy required')
    all_codes=set(c['symbols'])
    links=links or {}
    paths=c['paths']
    reasons=defaultdict(list)
    def block(targets,cause,source,at,release):
        for code in sorted(all_codes if policy=='strict' or not targets else targets):
            reasons[code].append(dict(cause=cause,source=source,at=at,release=release))

    by_topic=defaultdict(set)
    for company in companies(settings(c)['companies_db'],now):
        if company['symbol'] in all_codes:
            for rel in company['relations']:
                if rel['state']=='確認済み':
                    by_topic[rel['topic']].add(company['symbol'])
    def related(code):
        result={code}
        for link in links.get(code,[]):
            if link['source'] and stamp(link['verified_at'])<=now:
                result.add(link['symbol'])
        return result & all_codes
    queries=rss_queries(c)
    def targets(key):
        if key in all_codes:return related(key)
        if key.startswith('@industry:') and key in queries:
            return set().union(*(by_topic[t] for t in local_topics(queries[key]))) or all_codes
        return all_codes

    jobs={r['name']:r for r in rows(paths['runtime'],'SELECT * FROM jobs')}
    job=jobs.get('news',{})
    when=job.get('finished_at')
    ttl=2*c['intervals']['news']
    if policy=='strict' and (job.get('status')!='ok' or not when or not 0<=(now-stamp(when)).total_seconds()<=ttl):
        block(None,'NEWS_GLOBAL','news',when,'全検索成功・鮮度回復')
    runs={r['symbol']:r for r in rows(paths['news'],'SELECT * FROM fetch_runs WHERE id IN (SELECT MAX(id) FROM fetch_runs GROUP BY symbol)')}
    meta=rows(paths['runtime'],"SELECT value FROM runtime_meta WHERE key='rss_schedule'")
    feeds=json.loads(meta[0]['value'])['feeds'] if meta else {}
    good=0
    for key,query in queries.items():
        run=runs.get(key,{})
        at=run.get('finished_at')
        feed=feeds.get(key,{})
        valid=(run.get('status')=='ok' and run.get('feed_url')==feed_url(query,exact=not key.startswith('@'))
               and at and 0<=(now-stamp(at)).total_seconds()<=ttl
               and (not meta or (feed.get('hash')==digest(query) and feed.get('status')=='ok' and
                    feed.get('success') and 0<=(now-stamp(feed['success'])).total_seconds()<=ttl)))
        if valid:good+=1
        else:block(targets(key),'RSS_'+str(run.get('status','missing') if run.get('status')!='ok' else 'stale_or_changed'),key,at,'該当検索の正常更新')
    if policy=='scoped' and good==len(queries) and job.get('status')!='ok':
        block(None,'UNRESOLVED_COLLECTION','news',when,'集計失敗の解消')
    budget=budget_status(c,now)
    budget_stop=budget.get('daily_remaining_usd')==0 or budget.get('monthly_remaining_jpy')==0
    last=rows(paths['runtime'],"SELECT detail,at FROM logs WHERE job='analysis' ORDER BY id DESC LIMIT 1")
    if last and stamp(last[0]['at'])<=now and last[0]['detail']=='budget_limit_or_unresolved_reservation':
        budget_stop=True
    records={}
    for r in rows(paths['runtime'],'''SELECT q.*,e.reason FROM analysis_queue q LEFT JOIN queue_exclusions e ON q.id=e.id'''):
        if stamp(r['updated_at'])>now:
            block(None,'TIME_UNKNOWN',r['id'],None,'時刻整合の確認')
            continue
        if (now-stamp(r['updated_at'])).total_seconds()<=7*86400:
            records[r['id']]=(json.loads(r['payload']),r['status'],r['reason'],r['updated_at'])
    # Include articles which have arrived between the analysis and paper cycles.
    for a in candidates(c,now):
        ident=queue_id(a,c)
        if ident in records:
            _,status,reason,at=records[ident]
            records[ident]=(a,status,reason,at)
        else:records[ident]=(a,'pending',None,a['first_seen_at'])
    usable=defaultdict(set)
    scoped_sources={}
    for item in news.items:
        if (item['status']=='ok' and not item['quality'] and item['available_at']
            and stamp(item['available_at'])<=now and stamp(item['started_at'])<=now
            and 0<=(now-stamp(item['first_seen_at'])).total_seconds()<=7*86400
            and 0<=(now-stamp(item['published_at'])).total_seconds()<=7*86400):
            if item['result'].get('impacts'):
                usable[event_cluster(item['source'])].update(item['source']['symbols'])
    for ident,(a,status,reason,at) in records.items():
        if reason in ('old_published_at','old_first_seen_at') and status=='excluded':continue
        if policy=='scoped' and incidental(a):
            scoped_sources.setdefault(a['id'],set())
            continue
        q=classify(a,c,now)
        tags=set(a.get('scope_tags',[]))-{'company'}
        codes=set(a.get('matched_codes',[] if tags else a.get('symbols',[])))|set(q['direct_symbols'])
        scope=set().union(*(targets(k) for k in tags),*(related(k) for k in codes if k in all_codes))
        text=a['title']+' '+a.get('body','')
        if q['category']=='macro' or any(w in text for w in ('為替','日銀','政策金利','金融政策','FRB','雇用統計','CPI','原油','地政学')):
            scope=all_codes
        for t in q['topics']:
            scope.update(by_topic[t])
        if not scope:scope=all_codes
        scoped_sources.setdefault(a['id'],set()).update(scope)
        covered=usable[event_cluster(a)]
        if status=='ok' and set(a['symbols'])<=covered:continue
        if policy=='scoped' and reason=='DUPLICATE_EVENT' and scope<=covered:continue
        cause={'failed':'AI_FAILED','started':'AI_STARTED','pending':'AI_BUDGET' if budget_stop else 'AI_PENDING',
               'ok':'AI_RESULT_UNAVAILABLE'}.get(status,reason or 'AI_UNRESOLVED')
        block(scope,cause,ident,at,'予算回復後に解析完了' if cause=='AI_BUDGET' else '有効な解析・根拠確認または対象期限終了')
    if policy=='scoped':
        # A failed broad AI request must not undo the verified scope in assessment().
        # Keep successful results intact, including all negative vetoes.
        for item in news.items:
            if item['status']!='ok' and item['news_id'] in scoped_sources:
                item['source']=dict(item['source'],symbols=sorted(scoped_sources[item['news_id']]))
    for code in all_codes:
        assessment=news.assessment(code,now.isoformat(),c['integration']['allow_indirect'])
        if assessment['status']=='UNKNOWN' or assessment['negative'] or (assessment['status']=='NONE' and c['integration']['no_news']=='block_buy'):
            reasons[code].append(dict(cause='IMPACT_'+('NEGATIVE' if assessment['negative'] else assessment['status']),
                source='AI',at=now.isoformat(),release='影響判定の更新・対象期限終了'))
    return dict(reasons),good
