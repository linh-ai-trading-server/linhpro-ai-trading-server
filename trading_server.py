import os, hmac, hashlib, json, re, threading, time, logging
from datetime import datetime, timezone
from contextlib import contextmanager
import psycopg2
from decimal import Decimal as D, ROUND_DOWN
from flask import Flask, request, jsonify
import requests
app=Flask(__name__)
app.config["MAX_CONTENT_LENGTH"]=16384
SPECS={'BTCUSD':('BTCUSD',D(1),D(3)), 'NERUSD':('NERUSD',D(10000),D(1)), 'XAUUSD':('XAUUSD',D(100),D(3)), 'US100':('US100.cash',D(1),D(3)), 'US30':('US30.cash',D(1),D(3)), 'JP225':('JP225.cash',D(10)/150,D(10)), 'GER40':('GER40.cash',D('1.10'),D(3)), 'USDJPY':('USDJPY',D(100000)/150,D(3)), 'EURUSD':('EURUSD',D(100000),D(3)), 'USOIL':('USOIL.cash',D(100),D(3))}
@contextmanager
def db():
    c=psycopg2.connect(os.environ['DATABASE_URL'],connect_timeout=5)
    try:
        with c:
            with c.cursor() as cur:
                cur.execute("SELECT pg_advisory_xact_lock(181001)")
                cur.execute("""CREATE TABLE IF NOT EXISTS rsi_v181_signals(
                    id TEXT PRIMARY KEY, payload TEXT NOT NULL, state TEXT NOT NULL,
                    delivery TEXT NOT NULL, created_at TIMESTAMPTZ DEFAULT now(),
                    updated_at TIMESTAMPTZ DEFAULT now(), message_id BIGINT,
                    CHECK(state IN ('PENDING','CONFIRMED','SKIPPED')),
                    CHECK(delivery IN ('SENDING','SENT','UNKNOWN')))""")
                cur.execute("""CREATE TABLE IF NOT EXISTS rsi_v182_queue(
                    id TEXT PRIMARY KEY REFERENCES rsi_v181_signals(id),
                    status TEXT NOT NULL DEFAULT 'QUEUED', attempts INTEGER NOT NULL DEFAULT 0,
                    due TIMESTAMPTZ DEFAULT now(), detail TEXT NOT NULL DEFAULT '')""")
                yield cur
    finally:
        c.close()

def auth(value,key):
    expected=os.environ.get(key,'')
    return bool(expected) and hmac.compare_digest(value,expected)
class DeliveryError(Exception):
    def __init__(self, status, detail, retry=0):
        self.status, self.detail, self.retry = status, detail, retry
        super().__init__(detail)

def tg(method,body):
    token=os.environ.get('RSI_BOT_TOKEN','').strip()
    if not token: raise DeliveryError('FAILED','missing RSI_BOT_TOKEN')
    try:
        r=requests.post('https://api.telegram.org/bot'+token+'/'+method,json=body,timeout=(3,8))
    except requests.exceptions.ConnectTimeout:
        raise DeliveryError('FAILED','connect timeout',5)
    except requests.exceptions.RequestException as e:
        raise DeliveryError('UNKNOWN',type(e).__name__)
    try: result=r.json()
    except ValueError: raise DeliveryError('UNKNOWN',f'HTTP {r.status_code}: invalid JSON')
    if not isinstance(result,dict): raise DeliveryError('UNKNOWN','invalid response')
    if r.ok and result.get('ok') is True: return result
    code=result.get('error_code',r.status_code)
    # Never log raw response text or request URL (may contain credentials).
    desc=str(result.get('description',''))
    known=next((x for x in ('chat not found','bot was blocked','bot is not a member','not enough rights','Unauthorized','BUTTON_DATA_INVALID','message is not modified','Too Many Requests','Forbidden','Bad Request') if x.lower() in desc.lower()),'unclassified rejection')
    detail=f'HTTP {r.status_code}; Telegram {code}; {known}'
    if code==429 and result.get('ok') is False:
        try: delay=max(1,min(3600,int(result.get('parameters',{}).get('retry_after',30))))
        except (ValueError,TypeError,AttributeError): delay=30
        raise DeliveryError('FAILED',detail,delay)
    raise DeliveryError('FAILED' if r.status_code in (400,401,403,404) and result.get('ok') is False else 'UNKNOWN',detail)

def parse(d):
    if not (d['version']=='1.8.1'): raise ValueError("invalid signal")
    source=d['source']; sym=source.split(':')[-1].upper().removesuffix('.CASH'); sym={'NEARUSD':'NERUSD'}.get(sym,sym)
    broker,k,cap=SPECS[sym]
    side,kind,tf=d['side'],d['kind'],d['tf']
    if not (side in ('BUY','SELL') and kind in ('A','B','A+B') and tf in ('M15','H1')): raise ValueError("invalid signal")
    if not (all(d[x] in ('UP','DOWN','UNKNOWN') for x in ('h4','h1','m15'))): raise ValueError("invalid signal")
    if not (isinstance(d['time'],int) and d['time']>0 and len(source)<100): raise ValueError("invalid signal")
    e,s=D(str(d['entry'])),D(str(d['sl']))
    if not (e.is_finite() and s.is_finite() and e>0 and s>0 and (e-s)*(1 if side=='BUY' else -1)>0): raise ValueError("invalid signal")
    unit=abs(e-s)*k; lot=min(D(100)/unit,cap).quantize(D('.01'),rounding=ROUND_DOWN)
    ident='R'+hashlib.sha256(f'{source}|{tf}|{d["time"]}|{side}|{kind}'.encode()).hexdigest()[:24]
    text=f'RSI CYCLE V1.8.1\nH4 {d["h4"]} | H1 {d["h1"]} | M15 {d["m15"]}\n{sym} {side} {kind} {tf}\nENTRY: {e}\nSL: {s}\nVOLUME: {lot} lot ({broker})\nRISK: ${lot*unit:.2f}\nID: {ident}'
    if lot<D('.01'): text+='\nKhông đủ lot tối thiểu; không đề xuất vào lệnh.'
    return ident,text,lot
@app.post('/rsi/<secret>')
def signal(secret):
    if not auth(secret,'RSI_WEBHOOK_SECRET'): return jsonify(error='unauthorized'),403
    try: d=request.get_json(); ident,text,lot=parse(d)
    except Exception: return jsonify(error='invalid signal'),400
    with db() as c:
        c.execute('INSERT INTO rsi_v181_signals(id,payload,state,delivery) VALUES(%s,%s,%s,%s) ON CONFLICT(id) DO NOTHING',(ident,json.dumps(d),'PENDING','SENDING'))
        if not c.rowcount:
            c.execute('SELECT state,delivery FROM rsi_v181_signals WHERE id=%s',(ident,))
            state,delivery=c.fetchone()
            return jsonify(status='duplicate',id=ident,state=state,delivery=delivery)
        c.execute('INSERT INTO rsi_v182_queue(id) VALUES(%s)',(ident,))
    ensure_worker()
    return jsonify(status='QUEUED',id=ident),200

log=logging.getLogger('gunicorn.error')

def deliver(d):
    ident,text,lot=parse(d)
    buttons=[[{'text':'ĐÃ VÀO LỆNH','callback_data':'rsi:C:'+ident},{'text':'BỎ QUA','callback_data':'rsi:S:'+ident}]] if lot>=D('.01') else [[{'text':'BỎ QUA','callback_data':'rsi:S:'+ident}]]
    chat=os.environ.get('RSI_CHAT_ID','').strip()
    if not re.fullmatch(r'-?\d+',chat): raise DeliveryError('FAILED','invalid RSI_CHAT_ID')
    result=tg('sendMessage',{'chat_id':chat,'text':text+'\nCHỜ XÁC NHẬN','reply_markup':{'inline_keyboard':buttons}})
    mid=result['result']['message_id']
    if not isinstance(mid,int): raise DeliveryError('UNKNOWN','invalid message_id')
    return mid

def process_one():
    with db() as c:
        # An interrupted send is ambiguous; never replay it automatically.
        c.execute("""UPDATE rsi_v182_queue SET status='UNKNOWN',detail='interrupted send'
            WHERE status='INFLIGHT' AND due < now() - interval '120 seconds' RETURNING id""")
        for (ident,) in c.fetchall():
            c.execute("UPDATE rsi_v181_signals SET delivery='UNKNOWN',updated_at=now() WHERE id=%s AND delivery='SENDING'",(ident,))
        c.execute("""SELECT q.id,s.payload,q.attempts FROM rsi_v182_queue q JOIN rsi_v181_signals s USING(id)
            WHERE q.status='QUEUED' AND q.due<=now() ORDER BY q.due LIMIT 1 FOR UPDATE OF q SKIP LOCKED""")
        row=c.fetchone()
        if not row: return False
        ident,payload,attempts=row
        c.execute("UPDATE rsi_v182_queue SET status='INFLIGHT',attempts=attempts+1,due=now() WHERE id=%s",(ident,))
    mid=None; retry=0; detail=''
    try: mid=deliver(json.loads(payload)); status='SENT'
    except DeliveryError as e: status,detail,retry=e.status,e.detail,e.retry
    except Exception as e: status,detail='UNKNOWN',type(e).__name__
    if retry and attempts<2: status='QUEUED'
    with db() as c:
        c.execute("UPDATE rsi_v182_queue SET status=%s,detail=%s,due=now()+%s*interval '1 second' WHERE id=%s AND status='INFLIGHT'",(status,detail,retry,ident))
        if c.rowcount:
            legacy={'SENT':'SENT','QUEUED':'SENDING'}.get(status,'UNKNOWN')
            c.execute("UPDATE rsi_v181_signals SET delivery=%s,message_id=COALESCE(%s,message_id),updated_at=now() WHERE id=%s",(legacy,mid,ident))
    log.warning('RSI delivery id=%s status=%s attempt=%s detail=%s',ident,status,attempts+1,detail)
    return True

_worker=None
_worker_lock=threading.Lock()
def worker_loop():
    while True:
        try: time.sleep(0.1 if process_one() else 2)
        except Exception as e:
            log.error('RSI worker error: %s',type(e).__name__)
            time.sleep(5)

def ensure_worker():
    global _worker
    with _worker_lock:
        if _worker is None or not _worker.is_alive():
            _worker=threading.Thread(target=worker_loop,daemon=True,name='rsi-delivery')
            _worker.start()

@app.before_request
def start_worker():
    ensure_worker()

@app.get('/')
def root():
    return jsonify(status='ok',version='1.8.2')

@app.post('/telegram')
def callback():
    if not auth(request.headers.get('X-Telegram-Bot-Api-Secret-Token',''),'RSI_TELEGRAM_SECRET'): return '',403
    q=(request.get_json() or {}).get('callback_query')
    if not q: return '',200
    msg=q.get('message',{}); chat=str(msg.get('chat',{}).get('id')); uid=str(q.get('from',{}).get('id'))
    if chat!=os.environ['RSI_CHAT_ID'].strip() or uid not in [x.strip() for x in os.environ['RSI_ADMIN_IDS'].split(',')]: return '',403
    parts=q.get('data','').split(':')
    if len(parts)!=3 or parts[0]!='rsi' or parts[1] not in ('C','S'): return '',400
    _,action,ident=parts; state='CONFIRMED' if action=='C' else 'SKIPPED'
    with db() as c:
        c.execute('SELECT payload,state,message_id FROM rsi_v181_signals WHERE id=%s FOR UPDATE',(ident,))
        row=c.fetchone()
        if not row: return '',404
        if row[2] is not None and row[2]!=msg.get('message_id'): return '',403
        if action=='C' and parse(json.loads(row[0]))[2]<D('.01'): return '',400
        c.execute("UPDATE rsi_v181_signals SET state=%s,updated_at=now() WHERE id=%s AND state='PENDING'",(state,ident))
        c.execute('SELECT state FROM rsi_v181_signals WHERE id=%s',(ident,))
        state=c.fetchone()[0]
    try:
        try: tg('answerCallbackQuery',{'callback_query_id':q['id'],'text':state})
        except Exception: pass
        tg('editMessageText',{'chat_id':chat,'message_id':msg['message_id'],'text':parse(json.loads(row[0]))[1]+'\n'+('ĐÃ VÀO LỆNH' if state=='CONFIRMED' else 'BỎ QUA'),'reply_markup':{'inline_keyboard':[]}})
    except Exception as e:
        log.warning('RSI callback edit failed: %s',str(e) if isinstance(e,DeliveryError) else type(e).__name__)
        return '',502
    return '',200
@app.get('/health')
def health():
    with db() as c:
        c.execute('SELECT state,delivery,count(*) FROM rsi_v181_signals GROUP BY state,delivery')
        counts=[dict(state=a,delivery=b,count=n) for a,b,n in c.fetchall()]
        c.execute('SELECT status,count(*) FROM rsi_v182_queue GROUP BY status')
        queue=dict(c.fetchall())
    return jsonify(version='1.8.2',status='ok',database='connected',counts=counts,queue=queue)
