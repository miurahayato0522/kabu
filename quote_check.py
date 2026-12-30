"""Read-only kabu station quote validation; never records ticks or sends orders."""
from datetime import datetime,timezone
import os
import time
from http.client import HTTPException
from kabu_collector import CollectorError,RequestError
from daily_backtest import positive
from system_data import stamp,JST


class QuoteFailure(ValueError):
    """Only sanitized diagnostic fields may be logged."""


def login(c,secret=None,interactive=False):
    from kabu_collector import KabuClient
    client=KabuClient('production')
    info=dict(endpoint=f'{client.base}/token',environment='production',stage='token',
              status='BLOCKED',token_received=False)
    if not c['network_enabled']:
        return None,dict(info,detail='NETWORK_DISABLED')
    secret=secret or os.environ.get('KABU_API_PASSWORD')
    if not secret and interactive:
        import getpass,sys,warnings
        if sys.stdin.isatty():
            with warnings.catch_warnings():
                warnings.simplefilter('error',getpass.GetPassWarning)
                try:secret=getpass.getpass('kabuステーションのAPIパスワード（非表示）: ')
                except (EOFError,getpass.GetPassWarning,OSError):pass
    if not secret:
        return None,dict(info,detail='KABU_API_PASSWORD_NOT_SET')
    try:
        client.authenticate(secret)
    except (CollectorError,OSError,HTTPException) as exc:
        if isinstance(exc,RequestError):info.update(exc.info)
        return None,dict(info,detail='AUTH_REQUEST_FAILED',error=type(exc).__name__)
    return client,dict(info,status='PASS',token_received=True,result_code=0,http_status=client.http_status)


def receive(client,code,clock):
    start=time.monotonic()
    try:
        quote=client.board(code)
    except (CollectorError,OSError,HTTPException) as exc:
        failure=dict(symbol=code,status='COMMUNICATION_FAILED',error=type(exc).__name__,
                     stage='board',received_at=None,elapsed_ms=round((time.monotonic()-start)*1000,2))
        if isinstance(exc,RequestError):failure.update(exc.info)
        return None,failure
    received=clock()
    row=dict(symbol=code,received_at=received.isoformat(),
             elapsed_ms=round((time.monotonic()-start)*1000,2))
    if not isinstance(quote,dict):
        return None,dict(row,status='INVALID_RESPONSE')
    price=quote.get('CurrentPrice')
    market=quote.get('Exchange')
    row.update(current_price=price if positive(price) else None,
               exchange=market if type(market) is int else None)
    if quote.get('Symbol')!=code:status='SYMBOL_MISMATCH'
    elif row['exchange']!=1:status='EXCHANGE_MISMATCH'
    elif price is None:status='MISSING_PRICE'
    elif not positive(price):status='INVALID_PRICE'
    elif not quote.get('CurrentPriceTime'):status='MISSING_TIME'
    else:
        try:
            at=stamp(quote['CurrentPriceTime'])
            age=(received-at).total_seconds()
            row.update(current_price_time=at.isoformat(),age_seconds=age)
            status='FUTURE_TIME' if age<0 else ('STALE' if age>60 else 'PASS')
        except (ValueError,TypeError,OverflowError):
            status='INVALID_TIME'
    return quote,dict(row,status=status)


def _market_open(c,now):
    from system_status import sessions
    return sessions(now)['is_session'] and any(start<=now.astimezone(JST).strftime('%H:%M')<=end for start,end in c['trading_hours'])


def check(c,now=None,client=None,secret=None,clock=None):
    clock=clock or ((lambda:now) if now is not None else (lambda:datetime.now(timezone.utc)))
    now=now or clock()
    if not _market_open(c,now):
        return dict(status='WAITING_MARKET',quotes=[],detail='XTKS market closed; no authentication or API call')
    auth=None
    if client is None:
        client,auth=login(c,secret,interactive=True)
        if client is None:return dict(auth,quotes=[])
    rows=[];errors=[]
    for code in c['symbols']:
        _,row=receive(client,code,clock)
        rows.append(row)
        if row['status']!='PASS':errors.append(code)
        if row.get('api_code')==4001009 or row.get('http_status') in (401,403,429):break
    return dict(status='PASS' if not errors else 'BLOCKED',auth=auth,quotes=rows,detail='all quotes validated' if not errors else 'failed: '+','.join(errors))
