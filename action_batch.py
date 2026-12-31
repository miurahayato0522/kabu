"""Create review sheets, never infer absence from missing observations."""
import argparse
from datetime import datetime,timezone,date,timedelta
import json,re
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import urlopen
from xml.etree import ElementTree
from system_runtime import read_config
from system_status import sessions,account
from system_data import stamp,encode,digest
from corporate_actions import ConfirmedActions
import sqlite3

TOYOTA='https://global.toyota/export/jp/allnews_rss.xml'


def hints(raw):
    if len(raw)>2_000_000 or b'<!DOCTYPE' in raw.upper():raise ValueError('Invalid feed')
    items=ElementTree.fromstring(raw).findall('.//{*}item')
    if not items:raise ValueError('No readable RSS items')
    out=[]
    for item in items:
        title=item.findtext('{*}title','')
        link=item.findtext('{*}link','')
        if not title:raise ValueError('Missing title')
        if not re.search('株式分割|株式併合|配当|権利|基準日|株式交換|訂正|取消',title):continue
        if urlsplit(link).hostname!='global.toyota' or urlsplit(link).scheme!='https':raise ValueError('Unexpected IR URL')
        out.append(dict(symbol='7203',url=link,title=title,correction=bool(re.search('訂正|取消',title))))
    return out


def sheet(c,now,end=None,fetch=False):
    import exchange_calendars as xc
    cal=sessions(now)
    end=end or cal['next_session']
    today=cal['today']
    prior=cal['previous_day'] if cal['is_session'] else cal['analysis_day']
    start=min(account(c,now).get('day') or prior,prior)
    if not 0<(date.fromisoformat(end)-date.fromisoformat(start)).days<=366:raise ValueError('Invalid range')
    days=xc.get_calendar('XTKS',start=str(date.fromisoformat(start)-timedelta(days=10)),end=end).sessions
    targets=[]
    prev=start
    checker=ConfirmedActions(c['paths']['actions'])
    for day in (str(d.date()) for d in days if start<str(d.date())<=end):
        for code in c['symbols']:
            try:
                if checker.between(code,prev,day,now):continue
            except (ValueError,OSError,sqlite3.Error):pass
            targets.append(dict(symbol=code,day=day,kind='',factor=None,ex_day='',record_day='',
                                effective_day='',source_url='',retrieved_at='',correction_checked=False,approved=False))
        prev=day
    feed=dict(status='not_requested',url=TOYOTA)
    if fetch and '7203' in c['symbols']:
        try:
            with urlopen(TOYOTA,timeout=10) as response:
                items=hints(response.read(2_000_001))
            feed.update(status='reference_only',items=items,fetched_at=datetime.now(timezone.utc).isoformat())
        except Exception as exc:feed.update(status='FAILED',error=type(exc).__name__)
    return dict(start_exclusive=start,end=end,created_at=now.isoformat(),reference=feed,
                reviewer='',common_url='',common_retrieved_at='',rows=targets,
                target_hash=digest([[x['symbol'],x['day']] for x in targets]))


def prepare(doc,c,now):
    if not doc['reviewer'].strip() or stamp(doc['created_at'])>now:raise ValueError('Reviewer and valid creation time required')
    keys=[[x['symbol'],x['day']] for x in doc['rows']]
    if digest(keys)!=doc['target_hash']:raise ValueError('Targets changed; regenerate')
    output=[]
    for r in doc['rows']:
        if r['approved'] is not True:continue
        day=r['day'];code=r['symbol']
        if code not in c['symbols'] or not doc['start_exclusive']<day<=doc['end']:raise ValueError('Unexpected target')
        url=r['source_url'] or doc['common_url']
        retrieved=r['retrieved_at'] or doc['common_retrieved_at']
        if (urlsplit(url).scheme!='https' or not urlsplit(url).hostname or stamp(retrieved)>now
            or r['correction_checked'] is not True):raise ValueError('Verify evidence, acquisition time and corrections')
        kind=r['kind']
        if kind not in ('none','split','reverse','dividend','other'):raise ValueError('Select an explicit kind')
        if kind=='none':
            if any(r[k] for k in ('ex_day','record_day','effective_day')) or r['factor'] not in (None,1):raise ValueError('Contradictory absence')
        else:
            if r['ex_day']!=day:raise ValueError('Apply on ex-day only')
            for k in ('ex_day','record_day','effective_day'):
                if r[k]:date.fromisoformat(r[k])
            if kind in ('split','reverse') and not (day<=r['record_day'] and day<=r['effective_day']):raise ValueError('Verify dates')
        supported=kind in ('split','reverse')
        factor=r['factor'] if supported else 1
        if type(factor) not in (float,int) or not (0<factor<float('inf')) or (kind=='split' and factor>=1) or (kind=='reverse' and factor<=1):
            raise ValueError('Verify price factor')
        evidence=dict(r,source_url=url,retrieved_at=retrieved,reviewer=doc['reviewer'],
                      start_exclusive=doc['start_exclusive'],end=doc['end'])
        output.append(dict(symbol=code,day=day,kind=kind if supported or kind=='none' else 'unsupported',
                           factor=factor,verified_at=now.isoformat(),evidence=encode(evidence)))
    if not output:raise ValueError('No approved rows')
    return output


if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--config',default='config/paper.json')
    p.add_argument('--through')
    p.add_argument('--toyota-rss',action='store_true')
    p.add_argument('--reviewed',type=Path)
    p.add_argument('--output',type=Path,required=True)
    a=p.parse_args()
    c=read_config(a.config)
    now=datetime.now(timezone.utc)
    result=prepare(json.loads(a.reviewed.read_text(encoding='utf-8-sig')),c,now) if a.reviewed else sheet(c,now,a.through,a.toyota_rss)
    with a.output.open('x',encoding='utf-8') as f:json.dump(result,f,ensure_ascii=False,indent=2)
    print(a.output,len(result if a.reviewed else result['rows']),'件 / DB変更なし')
    if not a.reviewed:print('IR:',result['reference']['status'],'候補は要照合。ゼロ件は確認根拠になりません。')
