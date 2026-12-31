"""Forward paper comparisons. Read-only inputs. No network or paid analysis."""
import argparse,json,time
from datetime import datetime,timezone
from pathlib import Path
from system_runtime import read_config,Runtime,process_lock,rss_queries
from system_data import stamp,provider,encode,JST
from system_status import rows,account,sessions
from system_strategy import MovingAverage
from system_paper import step,live_marks
from system_backtest import Account
from system_risk import RiskLimits
from system_news import NewsStore
from system_integration import BusinessImpactStrategy
from corporate_actions import ConfirmedActions
from paper_scope import evaluate
from system_queue import budget_status

ROOT=Path(__file__).resolve().parent
MODES={'A':'MA','B':'LightGBM','C':'MA+news','D':'LightGBM+news'}


def ledger(c,mode,policy):
    if mode not in MODES or policy not in ('strict','scoped'):raise ValueError('invalid mode/policy')
    suffix=policy if mode in 'CD' else 'chart'
    path=ROOT/'data'/'paper_lab'/(mode+'_'+suffix+'.sqlite3')
    if path.is_symlink() or path.resolve().parent!=ROOT/'data'/'paper_lab' or str(path.resolve()) in c['paths'].values():
        raise ValueError('Unsafe comparison ledger')
    return path


def gates(c,now,policy,links):
    path=c['paths']['ai']
    news=NewsStore(path if Path(path).is_file() else None,[now.isoformat()]*2)
    news.coverage_policy='paper-lab-'+policy
    blocks,good=evaluate(c,now,news,policy,links)
    return news,blocks,good


def advance(c,mode,policy,links,model,now):
    if c['mode']!='paper' or not Runtime(c).trading_time(now):raise ValueError('Outside session')
    job=rows(c['paths']['runtime'],"SELECT * FROM jobs WHERE name='prices'")
    if not job or job[0]['status']!='ok' or not 0<=(now-stamp(job[0]['finished_at'])).total_seconds()<=60:
        raise ValueError('Prices failed or stale')
    chart=MovingAverage()
    if mode in 'BD':
        from system_model import ReturnModel
        chart=ReturnModel(model,c['chart'].get('threshold',0))
        if chart.metadata['kind']!='chart':raise ValueError('Need chart-only model')
    strategy=chart
    blocks={}
    if mode in 'CD':
        news,blocks,_=gates(c,now,policy,links)
        strategy=BusinessImpactStrategy(chart,news,c['integration'])
    bars=provider(c['paths']['prices']).bars(list(c['symbols']))
    acc=Account(c['initial_cash'],RiskLimits(**c['risk']),**c['costs'])
    return step(ledger(c,mode,policy),bars,c['paths']['ticks'],strategy,acc,now,
                stop_new=Path(c['paths']['stop_new']).exists(),actions=ConfirmedActions(c['paths']['actions']),
                daily_once=True,buy_blocks=blocks)


def status(c,mode,policy,links,model,now,detail):
    from system_status import snapshot
    s=snapshot(c,now)
    if mode:
        path=ledger(c,mode,policy)
        acc=account(dict(c,paths=dict(c['paths'],ledger=str(path))),now)
    else:
        path=c['paths']['ledger']
        acc=s['account']
    codes=list(c['symbols'])
    n=len(codes)
    q=s['queue']
    budget=q['budget']
    reasons={k:[] for k in codes}
    if not mode or mode in 'CD':
        blocks,good=gates(c,now,policy if mode else 'strict',links)[1:]
        for code,entries in blocks.items():reasons[code].extend(sorted(set(r['cause'] for r in entries)))
    else:
        blocks={}
        good=sum(r['fresh'] for r in s['rss_queries'] if r['symbol'] in rss_queries(c))
    cal=s['calendar']
    target=cal['today'] if cal['is_session'] and now.astimezone(JST).strftime('%H:%M')<='15:30' else cal['next_session']
    prior=cal['previous_day'] if target==cal['today'] else cal['analysis_day']
    state=rows(path,"SELECT payload FROM system_state WHERE key='account'")
    saved=json.loads(state[0]['payload']) if state and acc.get('cash') is not None else {}
    a=saved.get('account',{})
    shared=[]
    if not Runtime(c).trading_time(now):shared.append('時間外')
    if acc.get('cash') is None:shared.append('口座時刻異常')
    if Path(c['paths']['stop_new']).exists():shared.append('手動停止')
    if any(x.startswith('確定日足不足') for x in s['stop_new_reasons']):shared.append('日足不足')
    job=s['jobs'].get('prices',{})
    fresh=job.get('status')=='ok' and job.get('finished_at') and 0<=(now-stamp(job['finished_at'])).total_seconds()<=60
    if not fresh:shared.append('価格ジョブ未確認')
    marks={}
    if s['last_tick_received_at']:
        for k in codes:
            try:marks[k+'0']=live_marks(c['paths']['ticks'],[k+'0'],now)[k+'0']['price']
            except (ValueError,KeyError,TypeError):pass
    if len(marks)!=n:shared.append('欠損/60秒超/切断')
    if mode in ('B','D'):
        try:
            from system_model import ReturnModel
            m=ReturnModel(model)
            if m.metadata['kind']!='chart' or stamp(m.metadata['created_at'])>now:shared.append('モデル不適合')
        except (OSError,ValueError,ImportError):shared.append('モデル未確認')
    confirmed=0
    for k in codes:
        sym=k+'0'
        try:
            if not ConfirmedActions(c['paths']['actions']).between(k,min(acc.get('day') or prior,prior),target,now):raise ValueError()
            confirmed+=1
        except (OSError,ValueError,__import__('sqlite3').Error):
            reasons[k].append('企業行動')
            if acc['positions'].get(sym):shared.append('保有株未確認')
        if acc['positions'].get(sym):reasons[k].append('保有中')
        if len(marks)==n and a.get('cash',acc.get('cash')) is not None:
            same=a.get('day')==cal['today']
            equity=acc['cash']+sum(v*marks[t] for t,v in acc['positions'].items() if v)
            cost=c['costs']
            reason=RiskLimits(**c['risk']).check(sym,100,marks[sym]*(1+(cost['slippage_bps']+cost['spread_bps']/2)/10000),
                acc['cash'],acc['positions'],marks,cost['fee'],equity-(a['day_start'] if same else acc['equity']),
                a['order_count'] if same else 0,same and [sym,'BUY'] in saved.get('sent',[]))
            if reason:reasons[k].append(reason)
    print(mode or '通常',s['bot_state'],s['market_state'])
    print('API認証', '直近取得成功' if fresh else '未確認', '価格',str(len(marks))+'/'+str(n),s['last_tick_received_at'])
    print('RSS鮮度内',str(good)+'/'+str(len(rss_queries(c))),'AI待ち',q['counts'].get('pending',0),'解析失敗',q['counts'].get('failed',0))
    print('利用/残 日USD',budget.get('daily_used_usd'),budget.get('daily_remaining_usd'),'月JPY',budget.get('monthly_used_jpy'),budget.get('monthly_remaining_jpy'))
    print('企業行動',target,str(confirmed)+'/'+str(n),'新規買い事前条件通過（シグナル別）',0 if shared else sum(not v for v in reasons.values()))
    print('全体停止',','.join(shared) or 'なし')
    print('資産',acc.get('equity'),'実現',acc.get('realized'),'評価損益',acc.get('unrealized'),'保有',{k:v for k,v in acc['positions'].items() if v})
    for k,v in reasons.items():print(k,','.join(v) or ('全体停止' if shared else '事前条件通過'))
    if detail:print(encode(dict(news=blocks,account=acc,jobs=s['jobs'],rss=s['rss_queries'],per_symbol=reasons,global_blocks=shared)))


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('command',choices=['status','step','watch'])
    p.add_argument('--lab',type=Path,default=ROOT/'config/paper_lab.json')
    p.add_argument('--mode',choices=MODES)
    p.add_argument('--policy',choices=['strict','scoped'])
    p.add_argument('--detail',action='store_true')
    args=p.parse_args()
    lab=json.loads(args.lab.read_text(encoding='utf-8-sig'))
    c=read_config(ROOT/lab['config'])
    policy=args.policy or lab['policy']
    model=ROOT/lab['model']
    clock=lambda:datetime.now(timezone.utc)
    if args.command=='status':
        return status(c,args.mode,policy,lab['links'],model,clock(),args.detail)
    errors=False
    with process_lock(ROOT/'data/paper_lab/compare.lock'):
        while True:
            if Runtime(c).trading_time(clock()):
                for mode in ([args.mode] if args.mode else MODES):
                    try:
                        rec=advance(c,mode,policy,lab['links'],model,clock())
                        print(mode,rec['at'],'資産',rec['equity'],'約定',len(rec['fills']),'ニュース停止',list(rec['news_blocks']),flush=True)
                    except Exception as exc:
                        errors=True
                        print(mode,'BLOCKED',type(exc).__name__,str(exc) if isinstance(exc,ValueError) else '',flush=True)
            else:print('市場時間外 待機',flush=True)
            if args.command=='step':return int(errors)
            time.sleep(15)


if __name__=='__main__':raise SystemExit(main())
