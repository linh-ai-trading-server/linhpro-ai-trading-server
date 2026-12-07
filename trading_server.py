import os, hmac, hashlib, json, re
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
                yield cur
    finally:
        c.close()

def auth(value,key):
    expected=os.environ.get(key,'')
    return bool(expected) and hmac.compare_digest(value,expected)
def tg(method,body):
    r=requests.post('https://api.telegram.org/bot'+os.environ['RSI_BOT_TOKEN']+'/'+method,json=body,timeout=8)
    r.raise_for_status(); result=r.json()
    if not result.get('ok'): raise RuntimeError('Telegram rejected')
    return result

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
    buttons=[[{'text':'ĐÃ VÀO LỆNH','callback_data':'rsi:C:'+ident},{'text':'BỎ QUA','callback_data':'rsi:S:'+ident}]] if lot>=D('.01') else [[{'text':'BỎ QUA','callback_data':'rsi:S:'+ident}]]
    try:
        result=tg('sendMessage',{'chat_id':os.environ['RSI_CHAT_ID'],'text':text+'\nCHỜ XÁC NHẬN','reply_markup':{'inline_keyboard':buttons}})
        mid=result['result']['message_id']; status='SENT'
    except Exception: status='UNKNOWN'; mid=None
    with db() as c: c.execute('UPDATE rsi_v181_signals SET delivery=%s,message_id=COALESCE(%s,message_id),updated_at=now() WHERE id=%s',(status,mid,ident))
    return jsonify(status=status,id=ident),200 if status=='SENT' else 502
@app.post('/telegram')
def callback():
    if not auth(request.headers.get('X-Telegram-Bot-Api-Secret-Token',''),'RSI_TELEGRAM_SECRET'): return '',403
    q=(request.get_json() or {}).get('callback_query')
    if not q: return '',200
    msg=q.get('message',{}); chat=str(msg.get('chat',{}).get('id')); uid=str(q.get('from',{}).get('id'))
    if chat!=os.environ['RSI_CHAT_ID'] or uid not in [x.strip() for x in os.environ['RSI_ADMIN_IDS'].split(',')]: return '',403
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
    except Exception: return '',502
    return '',200
@app.get('/health')
def health():
    with db() as c:
        c.execute('SELECT state,delivery,count(*) FROM rsi_v181_signals GROUP BY state,delivery')
        counts=[dict(state=a,delivery=b,count=n) for a,b,n in c.fetchall()]
    return jsonify(version='1.8.1',status='ok',database='connected',counts=counts)
