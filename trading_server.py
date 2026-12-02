from flask import Flask, request, jsonify
import requests
import json
import os
import csv
import threading
import math
import hmac
import re
import html
from contextlib import contextmanager
import psycopg2
from psycopg2.extras import RealDictCursor
from datetime import datetime, timezone, timedelta

app = Flask(__name__)
RELEASE_VERSION = "4.0.0"

# ==========================================
# CẤU HÌNH
# ==========================================
TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN", "DÁN_TOKEN_CỦA_BẠN")
CHAT_ID = os.environ.get("CHAT_ID", "DÁN_CHAT_ID_CỦA_BẠN")

RISK_USD = float(os.environ.get("RISK_USD", 100))
MAX_LOT = float(os.environ.get("MAX_LOT", 3.0))        # Trần volume an toàn (chỉnh theo vốn của bạn)
MIN_RISK_ATR = float(os.environ.get("MIN_RISK_ATR", 0.3))  # SL tối thiểu = 0.3 x ATR, gần hơn thì bỏ tín hiệu

# Tỷ giá quy đổi sang USD (chỉnh bằng biến môi trường trên Render khi tỷ giá lệch nhiều)
USDJPY = float(150.0)
EURUSD = float(1.10)

# Giá trị (USD) khi giá đi 1.00 điểm với 1 lot — đã đối chiếu với lệnh thật trên tài khoản của bạn
CONTRACT_SIZE = {
    "XAUUSD": 100,          # đã kiểm tra: 0.01 lot, giá đi 3.25 -> 3.25 USD
    "US100": 1,             # đã kiểm tra: 4 lot, giá đi 162.45 -> 649.80 USD
    "GER40": 1 * EURUSD,    # đã kiểm tra: 1 EUR/điểm/lot (~1.16 USD)
    "JP225": 10 / USDJPY,   # đã kiểm tra: ~0.063 USD/điểm/lot (10 JPY)
    "BTCUSD": 1,            # đã kiểm tra: 0.24 lot, giá đi 803.66 -> 192.88 USD
}

# Đã đối chiếu với lệnh thật 0.05 lot trên tài khoản của bạn (MT5):
CONTRACT_SIZE["EURUSD"] = 100000          # giá đi 0.00403 -> -20.15 USD
CONTRACT_SIZE["USDJPY"] = 100000 / USDJPY # ~627.6 USD / 1.00 / lot (100.000 JPY quy theo tỷ giá)
CONTRACT_SIZE["US30"] = 1                 # giá đi 966.02 -> +48.30 USD (1 USD/điểm/lot)
CONTRACT_SIZE["NEARUSD"] = 10000          # giá đi 0.187 -> -93.50 USD (1 lot = 10.000 NEAR)
CONTRACT_SIZE["USOIL"] = 100              # giá đi 0.129 -> -0.65 USD (1 lot = 100 thùng)
# Có thể ghi đè bằng biến môi trường trên Render, ví dụ CONTRACT_SIZE_JSON={"USOIL": 100}
try:
    CONTRACT_SIZE.update({k.upper(): float(v) for k, v in json.loads(os.environ.get("CONTRACT_SIZE_JSON", "{}")).items()})
except Exception as e:
    print(f"LỖI CONTRACT_SIZE_JSON: {e}")

TF_NAMES = {"1": "M1", "5": "M5", "15": "M15", "30": "M30", "60": "H1", "240": "H4", "D": "D1", "1D": "D1"}
SYMBOL_ALIAS = {"WTICOUSD": "USOIL", "USOILSPOT": "USOIL", "CL1!": "USOIL", "US30USD": "US30", "DJI": "US30"}

# Trần volume riêng cho từng mã (mã không có ở đây dùng MAX_LOT chung)
MAX_LOT_BY_SYMBOL = {"JP225": 10.0}  # 1 lot JP225 chỉ ~0.063 USD/điểm nên cần trần cao hơn

try:
    from zoneinfo import ZoneInfo
    TZ = ZoneInfo(os.environ.get("TZ_NAME", "Asia/Ho_Chi_Minh"))
except Exception:
    TZ = timezone(timedelta(hours=7))


def now_local():
    return datetime.now(TZ)


STATE_FILE = "h1_state.json"
CSV_FILE = "trading_report.csv"
_lock = threading.Lock()


# ==========================================
# TRẠNG THÁI H1 (lưu file để sống qua lần restart nhẹ)
# Lưu ý: ổ đĩa gói free của Render bị xóa khi redeploy/ngủ lâu,
# khi đó trạng thái về 0 (chưa xác định) cho đến khi H1 đổi xu hướng.
# ==========================================
def load_state():
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            return {k: int(v) for k, v in json.load(f).items()}
    except Exception:
        return {}


def save_state():
    with db() as c:
        for symbol, trend in h1_trend_state.items():
            c.execute('INSERT INTO trend_v37 VALUES (%s,%s) ON CONFLICT (symbol) DO UPDATE SET trend=EXCLUDED.trend', (symbol,trend))


@contextmanager
def db():
    conn = psycopg2.connect(os.environ['DATABASE_URL'], connect_timeout=5, cursor_factory=RealDictCursor)
    try:
        with conn:
            with conn.cursor() as cur:
                yield cur
    finally:
        conn.close()


def init_db():
    with db() as c:
        c.execute("CREATE TABLE IF NOT EXISTS trend_v37 (symbol text PRIMARY KEY, trend integer NOT NULL)")
        c.execute("CREATE TABLE IF NOT EXISTS signals_v37 (id bigserial PRIMARY KEY, created timestamptz DEFAULT now(), payload jsonb NOT NULL)")
        c.execute("CREATE TABLE IF NOT EXISTS risk_positions (id text PRIMARY KEY, symbol text NOT NULL, side text NOT NULL, entry double precision NOT NULL, sl double precision NOT NULL, qty double precision NOT NULL, multiplier double precision NOT NULL, initial_sl double precision NOT NULL, closed boolean NOT NULL DEFAULT false)")
        c.execute("CREATE TABLE IF NOT EXISTS signals_v382 (signal_id text PRIMARY KEY, payload jsonb NOT NULL, status text NOT NULL, message text, created timestamptz DEFAULT now())")
        c.execute("CREATE TABLE IF NOT EXISTS risk_updates (id bigint PRIMARY KEY)")


init_db()
with db() as c:
    c.execute('SELECT symbol, trend FROM trend_v37')
    h1_trend_state = {r['symbol']: r['trend'] for r in c.fetchall()}
  # {"XAUUSD": 1 (tăng) | -1 (giảm) | 0 (chưa rõ)}


# ==========================================
# TIỆN ÍCH
# ==========================================
def send_telegram_message(message):
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    payload = {"chat_id": CHAT_ID, "text": message, "parse_mode": "HTML"}
    try:
        response = requests.post(url, json=payload, timeout=10)
        print(f'Telegram HTTP {response.status_code}', flush=True)
    except Exception as e:
        print('Telegram transport failed', flush=True)


def write_to_csv(time_str, symbol, action, sig_type, entry, sl, tp1, tp2, tp3, vol, status):
    payload = dict(time=time_str, symbol=symbol, action=action, signal=sig_type, entry=entry, sl=sl, tp1=tp1, tp2=tp2, tp3=tp3, volume=vol, status=status)
    with db() as c:
        c.execute('INSERT INTO signals_v37 (payload) VALUES (%s::jsonb)', (json.dumps(payload, ensure_ascii=False),))


def to_float(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def normalize_symbol(raw):
    # "OANDA:XAUUSD" -> "XAUUSD"
    sym = str(raw or "").strip().upper().split(":")[-1]
    return SYMBOL_ALIAS.get(sym, sym)


def fmt_price(x, ref):
    """Số chữ số thập phân theo mức giá (EURUSD 5 số, USDJPY 3 số, chỉ số/vàng/BTC 2 số)."""
    ref = abs(ref)
    nd = 2 if ref >= 1000 else 3 if ref >= 100 else 4 if ref >= 10 else 5
    return f"{round(x, nd):.{nd}f}"


def parse_h1_action(action):
    """H1_/H4_ ..._UP / ..._DOWN -> 1 | -1 ; không phải tín hiệu xu hướng -> None"""
    a_ = action.upper()
    if a_.startswith("H1_") or a_.startswith("H4_"):
        if a_.endswith("_UP"):
            return 1
        if a_.endswith("_DOWN"):
            return -1
    return None


def trend_tf_of_action(action):
    return "H4" if action.upper().startswith("H4_") else "H1"


def parse_direction(action):
    a = action.upper()
    if a.endswith("_BUY") or a.endswith("_UP"):
        return "BUY"
    if a.endswith("_SELL") or a.endswith("_DOWN"):
        return "SELL"
    return None


def handle_h1_trend(symbol, trend, data=None, tf_name="H1"):
    """Chỉ cập nhật trạng thái xu hướng lớn (H1 hoặc H4) và báo tin, KHÔNG tạo thẻ vào lệnh."""
    data = data or {}
    if not symbol:
        print("Xu hướng bỏ qua: thiếu symbol")
        return
    with _lock:
        old = h1_trend_state.get(symbol, 0)
        h1_trend_state[symbol] = trend
        save_state()
    if old == trend:
        return  # không đổi thì không báo lại

    names = {1: "TĂNG", -1: "GIẢM", 0: "CHƯA RÕ"}
    icon = "📈" if trend == 1 else "📉"
    lines = [f"{icon} <b>{tf_name} BÁO ĐỘNG ({symbol}):</b> SuperTrend {tf_name} đổi sang <b>{names[trend]}</b>"
             f" (trước đó: {names[old]})."]

    price = to_float(data.get("price"))
    atr = to_float(data.get("atr"))
    if price > 0:
        info = f"💰 Giá đóng nến {tf_name}: <code>{price}</code>"
        if atr > 0:
            info += f" | ATR14: <code>{fmt_price(atr, price)}</code>"
        lines.append(info)
    st_cur = data.get("st_trend")
    if st_cur:
        lines.append(f"📊 SuperTrend khung chart hiện tại: {st_cur}")
    lines.append(f"🕒 {now_local().strftime('%d/%m %H:%M')} (nến {tf_name} đã đóng)")
    send_telegram_message("\n".join(lines))


# ==========================================
# XỬ LÝ TÍN HIỆU M15 (TRIGGER)
# ==========================================
# Gộp các tín hiệu cùng mã + cùng chiều + cùng nến (cùng giá đóng) thành MỘT tin ghi đủ lý do.
MERGE_WINDOW = float(os.environ.get("MERGE_WINDOW_SEC", 5))
_pending = {}
_pending_lock = threading.Lock()


def _flush_card(key):
    with _pending_lock:
        card = _pending.pop(key, None)
    if not card:
        return
    try:
        reasons = " + ".join(card["labels"])
        msg = (f"{card['status_text']} <b>{reasons}: {card['side_txt']} {card['symbol']}</b> ({card['entry_tf']})\n"
               f"{card['icon']} <b>SuperTrend{card['entry_tf']}:</b> {card['st_trend']}\n"
               f"💰 Entry: <code>{card['price']}</code>\n"
               f"🛑 SL: <code>{fmt_price(card['sl'], card['price'])}</code>\n"
               f"🎯 TP1: <code>{fmt_price(card['tp1'], card['price'])}</code> | "
               f"TP2: <code>{fmt_price(card['tp2'], card['price'])}</code> | "
               f"TP3: <code>{fmt_price(card['tp3'], card['price'])}</code>\n"
               f"{card['vol_line']}{card['capped_note']}")
        send_telegram_message(msg)
        write_to_csv(card["now_str"], card["symbol"], card["direction"], reasons, card["price"], card["sl"],
                     card["tp1"], card["tp2"], card["tp3"], card["vol"], card["status_text"])
    except Exception as e:
        print(f"Lỗi gửi tin gộp: {e}")


def process_signal_data(data):
    try:
        action = str(data.get("action", ""))
        symbol = normalize_symbol(data.get("symbol"))

        # 1) Tín hiệu đổi hướng xu hướng lớn (H1/H4) chỉ được nhận qua /webhook_h1
        # (alert trên chart đúng khung, nến đã đóng). Đến từ cổng vào lệnh -> bỏ qua.
        if parse_h1_action(action) is not None:
            print(f"BỎ QUA {action} từ /webhook_m15 (xu hướng chỉ nhận qua /webhook_h1)")
            return

        # 2) Tín hiệu vào lệnh
        direction = parse_direction(action)
        if direction is None:
            print(f"BỎ QUA action không nhận diện: {action}")
            return

        price = to_float(data.get("price"))
        high = to_float(data.get("high"))
        low = to_float(data.get("low"))
        atr = to_float(data.get("atr"))
        buf = to_float(data.get("buf"))
        if buf <= 0:
            buf = 0.5  # đệm SL mặc định như cũ
        st_trend = data.get("st_trend", "Không rõ")

        # Kiểm tra dữ liệu: thiếu/0 thì tuyệt đối không tính lệnh
        if price <= 0 or high <= 0 or low <= 0 or high < low or not (low <= price <= high):
            print(f"BỎ QUA dữ liệu không hợp lệ: {data}")
            return

        contract_size = CONTRACT_SIZE.get(symbol)  # None nếu chưa cấu hình
        current_trend = h1_trend_state.get(symbol, 0)

        # Tên khung xu hướng lớn (H1 hoặc H4) và khung vào lệnh (M15, H1...) do Pine gửi kèm
        htf_name = str(data.get("htf") or "H1").upper()
        if htf_name not in ("H1", "H4", "D"):
            htf_name = "H1"
        entry_tf = TF_NAMES.get(str(data.get("tf") or "15"), "M15")

        # Alert (bản mới) gửi kèm hướng xu hướng lớn của nến đã đóng -> dùng luôn và tự phục hồi state,
        # không phụ thuộc việc Render có bị reset hay không.
        h1_in = to_float(data.get("h1"))
        if h1_in in (1.0, -1.0):
            current_trend = int(h1_in)
            if h1_trend_state.get(symbol, 0) != current_trend:
                with _lock:
                    h1_trend_state[symbol] = current_trend
                    save_state()

        sig_label = "🔥 CẮT SLOW BASELINE"
        if "EARLY_WARNING" in action:
            sig_label = "⚠️ CẢNH BÁO SỚM"
        elif "PULLBACK" in action:
            sig_label = "🎯 RSI PULLBACK"
        elif "RSI" in action:
            sig_label = "⚡ RSI"

        # Trạng thái so với xu hướng lớn
        aligned = (current_trend == 1 and direction == "BUY") or \
                  (current_trend == -1 and direction == "SELL")
        if current_trend == 0:
            status_text = f"❔ {htf_name} CHƯA XÁC ĐỊNH (Chờ xác nhận)"
        elif aligned:
            status_text = f"✅ VÀO LỆNH NGAY (Thuận {htf_name})"
        else:
            status_text = f"⏳ CHỜ XÁC NHẬN (Ngược {htf_name})"

        if direction == "BUY":
            sl = low - buf
            risk = price - sl
            sign = 1
            side_txt, icon = "MUA", "📈"
        else:
            sl = high + buf
            risk = sl - price
            sign = -1
            side_txt, icon = "BÁN", "📉"

        if risk <= 0:
            return

        # SL quá sát so với ATR -> volume sẽ phình to, bỏ tín hiệu
        if atr > 0 and risk < MIN_RISK_ATR * atr:
            send_telegram_message(
                f"⚠️ Bỏ qua {side_txt} {symbol} ({sig_label}): SL quá gần "
                f"(risk {fmt_price(risk, price)} < {MIN_RISK_ATR} x ATR {fmt_price(atr, price)})")
            return

        capped_note = ""
        if contract_size is None:
            vol = ""
            vol_line = "📦 Vol: <code>chưa cấu hình contract size</code>"
        else:
            raw_vol = RISK_USD / (risk * contract_size)
            vol = max(round(raw_vol, 2), 0.01)
            max_lot = MAX_LOT_BY_SYMBOL.get(symbol, MAX_LOT)
            if vol > max_lot:
                vol = max_lot
                capped_note = f"\n⚠️ Volume đã bị giới hạn ở {max_lot} lots"
            vol_line = f"📦 Vol: <code>{vol} lots</code>"

        tp1, tp2, tp3 = (price + sign * risk * k for k in (3, 5, 7))
        now_str = now_local().strftime("%Y-%m-%d %H:%M:%S")

        card = {"symbol": symbol, "direction": direction, "side_txt": side_txt, "icon": icon,
                "entry_tf": entry_tf, "st_trend": st_trend, "price": price, "sl": sl,
                "tp1": tp1, "tp2": tp2, "tp3": tp3, "vol": vol, "vol_line": vol_line,
                "capped_note": capped_note, "status_text": status_text, "now_str": now_str,
                "labels": [sig_label]}
        key = (symbol, direction, entry_tf, price)
        with _pending_lock:
            existing = _pending.get(key)
            if existing is not None:
                if sig_label not in existing["labels"]:
                    existing["labels"].append(sig_label)
                return  # đã có tin đang chờ gửi cho nến này -> chỉ bổ sung lý do
            _pending[key] = card
        if MERGE_WINDOW <= 0:
            _flush_card(key)
        else:
            t = threading.Timer(MERGE_WINDOW, _flush_card, args=(key,))
            t.daemon = True
            t.start()
    except Exception as e:
        print(f"Lỗi xử lý: {e}")


# ==========================================
# CỔNG NHẬN TÍN HIỆU H1 (BIAS - SUPERTREND H1)
# ==========================================
@app.route('/webhook_h1', methods=['POST'])
def webhook_h1():
    try:
        data = request.get_json(force=True) or {}
        action = str(data.get("action", ""))
        symbol = normalize_symbol(data.get("symbol"))

        if not symbol:
            return jsonify({"status": "error", "message": "missing symbol"}), 400

        trend = parse_h1_action(action)
        if trend is None:
            return jsonify({"status": "ignored", "action": action})

        handle_h1_trend(symbol, trend, data, trend_tf_of_action(action))
        return jsonify({"status": "success", "current_trend": h1_trend_state.get(symbol, 0)})
    except Exception as e:
        print(f"LỖI webhook_h1: {e}")
        return jsonify({"status": "error", "message": str(e)}), 500


# ==========================================
# CỔNG NHẬN TÍN HIỆU M15 (TRIGGER)
# ==========================================
@app.route('/webhook_m15', methods=['POST'])
def webhook_m15():
    try:
        data = request.get_json(force=True) or {}
        # Chạy ngầm để trả lời TradingView ngay lập tức
        threading.Thread(target=process_signal_data, args=(data,), daemon=True).start()
        return jsonify({"status": "success - Queued"})
    except Exception as e:
        print(f"LỖI webhook_m15: {e}")
        return jsonify({"status": "error", "message": str(e)}), 500


# ==========================================
# HEALTH CHECK
# ==========================================
@app.route('/', methods=['GET'])
def home():
    return jsonify({
        "status": "running",
        "version": "3.8.2",
        "h1_states": h1_trend_state,
        "time": now_local().isoformat()
    })


def install(app, send):
    secret=os.getenv('TELEGRAM_WEBHOOK_SECRET','')
    chat=os.environ['CHAT_ID']
    users={x.strip() for x in os.getenv('RISK_ADMIN_IDS','').split(',') if x.strip()}
    limit=float(os.getenv('PORTFOLIO_RISK_LIMIT','300'))
    capital=float(os.getenv('ACCOUNT_CAPITAL','25000'))
    if not secret or not users or not all(x.isdigit() for x in users) or not all(math.isfinite(x) and x>0 for x in (limit,capital)): raise ValueError('Invalid risk configuration')
    def num(s):
        x=float(s)
        if not math.isfinite(x) or x<=0: raise ValueError('Số phải hữu hạn và > 0')
        return x
    def report(c):
        c.execute('SELECT r.* FROM risk_positions r WHERE NOT r.closed AND NOT EXISTS (SELECT 1 FROM positions_v13451 p WHERE p.position_id=r.id AND p.is_test) ORDER BY r.id')
        rows=c.fetchall()
        total=0; lines=['<b>V3.7 PORTFOLIO RISK</b>']
        for p in rows:
            r=max(0,(p['entry']-p['sl'])*(1 if p['side']=='BUY' else -1))*p['qty']*p['multiplier']; total+=r
            lines.append(f"{p['id']} | {p['symbol']} {p['side']} | ${r:.2f}")
        lines += [f'Tổng: ${total:.2f} / ${limit:.2f} ({100*total/capital:.2f}% vốn tham chiếu)', '⚠️ VƯỢT NGƯỠNG' if total>limit and not math.isclose(total,limit,rel_tol=1e-9,abs_tol=1e-8) else '⚠️ CHẠM NGƯỠNG' if math.isclose(total,limit,rel_tol=1e-9,abs_tol=1e-8) else 'Dưới ngưỡng theo dữ liệu đã nhập', 'Chỉ lệnh đã xác nhận; chưa đối soát broker; chưa gồm phí/trượt giá. Không chặn tín hiệu.']
        return '\n'.join(lines)
    @app.post('/telegram_risk')
    def telegram_risk():
        if not hmac.compare_digest(request.headers.get('X-Telegram-Bot-Api-Secret-Token',''),secret): return jsonify(error='unauthorized'),403
        d=request.get_json(silent=True)
        if not isinstance(d,dict): return jsonify(error='invalid update'),400
        if d.get('callback_query'):
            try: return callback_v1343(d['callback_query'])
            except Exception: return jsonify(error='callback processing failed'),503
        m=d.get('message') or {}
        if str(m.get('chat',{}).get('id'))!=chat or str(m.get('from',{}).get('id')) not in users: return jsonify(ok=True)
        a=m.get('text','').split()
        if not a: return jsonify(ok=True)
        cmd=a[0].split('@')[0].lower()
        if cmd not in ('/risk','/open','/sl','/reduce','/close','/riskhelp','/positions','/position','/history'): return jsonify(ok=True)
        try:
            with db() as c:
                c.execute('INSERT INTO risk_updates VALUES (%s) ON CONFLICT DO NOTHING RETURNING id',(d['update_id'],))
                if not c.fetchone(): return jsonify(ok=True)
                c.execute('SELECT pg_advisory_xact_lock(371343)')
                c.execute('SELECT pg_advisory_xact_lock(37001)')
                if cmd=='/open':
                    if len(a) not in (7,8): raise ValueError('/open ID SYMBOL BUY|SELL ENTRY SL LOT [USD_PER_POINT_PER_LOT]')
                    _,i,s,side,e,sl,q,*extra=a; s=normalize_symbol(s); side=side.upper(); e,sl,q=map(num,(e,sl,q)); k=num(extra[0] if extra else CONTRACT_SIZE.get(s,0))
                    if not all(re.fullmatch(r'[A-Za-z0-9_-]{1,32}',v) for v in (i,s)) or side not in ('BUY','SELL') or (e-sl)*(1 if side=='BUY' else -1)<=0: raise ValueError('ID/mã/chiều/SL không hợp lệ')
                    if re.fullmatch(r'P[a-f0-9]{32}',i): raise ValueError('ID dành riêng cho Position Engine')
                    c.execute('INSERT INTO risk_positions VALUES (%s,%s,%s,%s,%s,%s,%s,%s,false)',(i,s,side,e,sl,q,k,sl))
                elif cmd in ('/sl','/reduce','/close'):
                    if len(a)!=(2 if cmd=='/close' else 3): raise ValueError('Sai cú pháp')
                    c.execute('SELECT * FROM risk_positions WHERE id=%s AND NOT closed FOR UPDATE',(a[1],))
                    p=c.fetchone()
                    if not p: raise ValueError('Không tìm thấy lệnh mở')
                    if cmd=='/sl': c.execute('UPDATE risk_positions SET sl=%s WHERE id=%s',(num(a[2]),a[1]))
                    elif cmd=='/reduce':
                        q=num(a[2]);
                        if p['symbol'] in FTMO_BROKER_SPECS and (Decimal(str(q)) < Decimal('0.01') or Decimal(str(q)) % Decimal('0.01')): raise ValueError('Lot phải >= 0.01 và đúng bước 0.01')
                        if q>=p['qty']: raise ValueError('Nhập LOT còn lại nhỏ hơn LOT hiện tại; dùng /close nếu hết')
                        c.execute('UPDATE risk_positions SET qty=%s WHERE id=%s',(q,a[1]))
                    else: c.execute('UPDATE risk_positions SET closed=true WHERE id=%s',(a[1],))
                    c.execute('SELECT * FROM risk_positions WHERE id=%s',(a[1],)); new=c.fetchone()
                    lifecycle_record(c,p,new,cmd,str(m['from']['id']),d['update_id'])
                msg=lifecycle_read(c,cmd,a) if cmd in ('/positions','/position','/history') else report(c) if cmd!='/riskhelp' else '/open ID SYMBOL BUY|SELL ENTRY SL LOT [USD_PER_POINT_PER_LOT]\n/sl ID SL_MOI\n/reduce ID LOT_CON_LAI\n/close ID\n/risk\n/positions\n/position ID\n/history ID'
            for part in msg.split('\n---PAGE---\n'): send(part)
        except (ValueError, psycopg2.errors.UniqueViolation) as e:
            send('Không cập nhật: '+('ID đã tồn tại' if isinstance(e,psycopg2.errors.UniqueViolation) else str(e).replace('<','&lt;').replace('>','&gt;')))
        except Exception:
            return jsonify(error='risk processing failed'),503
        return jsonify(ok=True)
    return report


@app.get('/health/db')
def health_db():
    try:
        with db() as c:
            c.execute('SELECT 1')
        return jsonify(status='ok', database='connected', version='3.8.2', telegram_risk_enabled=bool(os.getenv('TELEGRAM_WEBHOOK_SECRET') and os.getenv('RISK_ADMIN_IDS')))
    except Exception:
        return jsonify(status='error', database='unavailable'), 503


if os.getenv('TELEGRAM_WEBHOOK_SECRET') and os.getenv('RISK_ADMIN_IDS'):
    risk_report = install(app, send_telegram_message)

# V3.8.2: separate authenticated endpoint; legacy routes remain unchanged.
from decimal import Decimal, ROUND_DOWN

SYNC_SYMBOLS = {'XAUUSD', 'JP225', 'US100'}
SYNC_TYPES = {'SLOW_BASELINE_CROSS', 'BASELINE_CROSS', 'RSI_PULLBACK'}

def sync_validate(d):
    if not isinstance(d, dict) or d.get('version') != '3.8.1' or d.get('event') != 'SIMULATED_ENTRY' or d.get('timeframe') != '60':
        raise ValueError('Invalid version/event/timeframe')
    s, side, source, ts = (d.get(k) for k in ('symbol','direction','source','bar_close_time'))
    if s not in SYNC_SYMBOLS or side not in ('BUY','SELL') or not isinstance(source,str) or not re.fullmatch(r'[A-Za-z0-9_.:!/-]{1,100}',source) or type(ts) is not int or not 0 < ts < 4102444800000:
        raise ValueError('Invalid symbol/source/direction/time')
    if d.get('signal_id') != f'{source}|60|{ts}|{side}': raise ValueError('Invalid signal_id')
    if d.get('h4_trend') not in ('UP','DOWN') or d.get('h1_trend') not in ('UP','DOWN','UNKNOWN'): raise ValueError('Invalid trend')
    signals=d.get('signals')
    if not isinstance(signals,list) or not signals or any(not isinstance(x,str) or x not in SYNC_TYPES for x in signals) or len(set(signals))!=len(signals): raise ValueError('Invalid signals')
    for k in ('entry','sl','target','target_r','risk_usd','sim_qty','sim_usd_per_point_per_unit','sim_planned_risk'):
        x=d.get(k)
        if type(x) not in (int,float) or not math.isfinite(x) or not 0<x<1e12: raise ValueError('Invalid '+k)
    e,sl,t=map(lambda k: Decimal(str(d[k])),('entry','sl','target'))
    sign=1 if side=='BUY' else -1
    if (e-sl)*sign<=0 or (t-e)*sign<=0: raise ValueError('Invalid SL/target direction')
    if not math.isclose(float(abs(t-e)/abs(e-sl)),d['target_r'],rel_tol=1e-6,abs_tol=1e-6): raise ValueError('Target R mismatch')
    if not math.isclose(d['risk_usd'],RISK_USD,rel_tol=1e-9): raise ValueError('Pine/server risk mismatch')
    for k in ('tp1','tp2','tp3','score','broker_lot'):
        if d.get(k) is not None: raise ValueError('Unexpected '+k)
    return d

def sync_size(d):
    s=d['symbol']; distance=abs(Decimal(str(d['entry']))-Decimal(str(d['sl'])))
    k=Decimal(str(CONTRACT_SIZE[s])); step=Decimal(str(json.loads(os.getenv('SYNC_LOT_STEP_JSON','{}')).get(s,0.01)))
    cap=Decimal(str(MAX_LOT_BY_SYMBOL.get(s,MAX_LOT)))
    if any(not x.is_finite() or x<=0 for x in (k,step,cap)): raise ValueError('Invalid lot configuration')
    lot=(min(Decimal(str(RISK_USD))/(distance*k),cap)/step).to_integral_value(rounding=ROUND_DOWN)*step
    return float(lot),float(lot*distance*k),float(k)

def sync_send(message):
    try:
        r=requests.post(f'https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage',json={'chat_id':CHAT_ID,'text':message},timeout=8)
        return r.ok and r.json().get('ok') is True
    except Exception:
        return False

@app.get('/health/sync')
def sync_health():
    try:
        with db() as c:
            c.execute('SELECT status,count(*) AS n FROM signals_v382 GROUP BY status')
            counts={r['status']:r['n'] for r in c.fetchall()}
        return jsonify(version='3.8.2',enabled=bool(os.getenv('SYNC_WEBHOOK_SECRET')),symbols=sorted(SYNC_SYMBOLS),counts=counts)
    except Exception: return jsonify(status='database unavailable'),503

@app.post('/webhook_v382/<secret>')
def webhook_v382(secret):
    expected=os.getenv('SYNC_WEBHOOK_SECRET','')
    if not expected or not hmac.compare_digest(secret,expected): return jsonify(error='unauthorized'),403
    if request.content_length and request.content_length>16384: return jsonify(error='payload too large'),413
    try:
        d=sync_validate(request.get_json(silent=True)); lot,risk,k=sync_size(d)
        payload=json.dumps(d,sort_keys=True,allow_nan=False)
        limit=float(os.getenv('PORTFOLIO_RISK_LIMIT','300'))
        with db() as c:
            c.execute('SELECT pg_advisory_xact_lock(37001)')
            c.execute('INSERT INTO signals_v382 (signal_id,payload,status) VALUES (%s,%s::jsonb,%s) ON CONFLICT DO NOTHING RETURNING signal_id',(d['signal_id'],payload,'sending'))
            if not c.fetchone():
                c.execute('SELECT payload,status FROM signals_v382 WHERE signal_id=%s',(d['signal_id'],)); old=c.fetchone()
                if old['payload']!=d: return jsonify(error='signal conflict'),409
                return jsonify(status='duplicate',delivery=old['status'])
            c.execute("SELECT COALESCE(SUM(GREATEST(0,(entry-sl)*CASE WHEN side='BUY' THEN 1 ELSE -1 END)*qty*multiplier),0) AS total FROM risk_positions r WHERE NOT closed AND NOT EXISTS (SELECT 1 FROM positions_v13451 p WHERE p.position_id=r.id AND p.is_test)")
            total=float(c.fetchone()['total']); projected=total+risk
            warning='VUOT NGUONG' if projected>limit else 'CHAM NGUONG' if math.isclose(projected,limit) else 'DUOI NGUONG'
            message='\n'.join([f"V3.8.2 | {d['symbol']} {d['direction']}", 'SIMULATED ENTRY - CHO XAC NHAN',f"H4: {d['h4_trend']} | H1: {d['h1_trend']}",f"Signals: {', '.join(d['signals'])}",f"Profile: {d.get('profile')} | PB: {d.get('pullback_number')} | Base: {d.get('baseline_number')}",f"Entry: {d['entry']} | SL: {d['sl']}",f"Target: {d['target']} ({d['target_r']}R)",f"Lot de xuat: {lot:g} | Risk: ${risk:.2f} (budget ${RISK_USD:g})",f"USD/point/lot: {k:.8g}",f"Risk hien tai: ${total:.2f} | Du kien: ${projected:.2f}/${limit:g} | {warning}", 'Lot=0: khong du khoi luong toi thieu' if lot==0 else 'Kiem tra lot va he so broker truoc khi xac nhan', 'Chua doi soat broker; chua gom phi/truot gia. Khong chan tin hieu.',d['signal_id']])
            c.execute('UPDATE signals_v382 SET message=%s WHERE signal_id=%s',(message,d['signal_id']))
        ok=sync_send(message)
        with db() as c: c.execute('UPDATE signals_v382 SET status=%s WHERE signal_id=%s',('sent' if ok else 'delivery_uncertain',d['signal_id']))
        return jsonify(status='accepted',delivery='sent' if ok else 'delivery_uncertain',lot=lot,risk=risk)
    except (ValueError,TypeError,KeyError,ArithmeticError): return jsonify(error='invalid signal or configuration'),400
    except Exception: return jsonify(error='processing failed'),503


# V3.13.4.2 receiver: isolated from legacy routes.
V134_SYMBOLS = {'BTCUSD','XAUUSD','US100','JP225','USDJPY','EURUSD','USOIL','US30','GER40','NEARUSD'}
V134_EVENTS = {'ENTRY_SIGNAL','EXIT_WARNING','TRACKING_ENDED_JMA150','TRACKING_ENDED_RETENTION'}

def validate_v134(d):
    if not isinstance(d,dict) or d.get('version')!='3.13.4.1' or d.get('event') not in V134_EVENTS: raise ValueError('version/event')
    k=d.get('type'); side=d.get('direction'); source=d.get('source')
    if type(k) is not int or k not in (1,2,3) or side not in ('BUY','SELL') or not isinstance(source,str) or not re.fullmatch(r'[A-Za-z0-9_.:!/-]{1,100}',source): raise ValueError('identity')
    if not isinstance(d.get('symbol'),str) or normalize_symbol(d['symbol']) not in V134_SYMBOLS or normalize_symbol(source.split(':')[-1]) != normalize_symbol(d['symbol']): raise ValueError('symbol')
    if d.get('timeframe') != ('60' if k==2 else '15'): raise ValueError('timeframe')
    for key in ('entry_time','bar_close_time','warning_number','score','peak_score','h1_age','local_age','reset_count'):
        if type(d.get(key)) is not int: raise ValueError(key)
    if not 0<d['entry_time']<=d['bar_close_time']<4102444800000: raise ValueError('time')
    sid=f"{source}|T{k}|{d['entry_time']}|{side}"
    if d.get('signal_id')!=sid or d.get('event_id')!=f"{sid}|{d['event']}|{d['bar_close_time']}": raise ValueError('ID')
    for key in ('entry','sl','current_price','risk_usd','risk_distance'):
        if type(d.get(key)) not in (int,float) or not math.isfinite(d[key]) or not 0<d[key]<1e12: raise ValueError(key)
    if (d['entry']-d['sl'])*(1 if side=='BUY' else -1)<=0 or not math.isclose(d['risk_distance'],abs(d['entry']-d['sl']),rel_tol=1e-6,abs_tol=1e-9) or d['risk_usd']!=RISK_USD: raise ValueError('risk')
    if d.get('threshold')!=(50 if k==2 else 70) or d.get('threshold_inclusive') is not (k==2): raise ValueError('threshold')
    pts=d.get('points')
    if not isinstance(pts,list) or len(pts)!=9 or any(type(x) is not int or not -10<=x<=25 for x in pts): raise ValueError('points')
    if not -10<=d['score']<=100 or not d['score']<=d['peak_score']<=100 or min(d[x] for x in ('warning_number','h1_age','local_age','reset_count'))<0: raise ValueError('score/count')
    if d['event']=='EXIT_WARNING' and (d['warning_number']<1 or d['score']<(50 if k==2 else 71)): raise ValueError('warning threshold')
    return d

def init_v134():
    with db() as c:
        c.execute("CREATE TABLE IF NOT EXISTS events_v1342 (event_id text PRIMARY KEY, signal_id text NOT NULL, payload jsonb NOT NULL, created timestamptz DEFAULT now())")
        c.execute("CREATE INDEX IF NOT EXISTS events_v1342_signal_idx ON events_v1342(signal_id)")
init_v134()

@app.get('/health/v1342')
def health_v1342():
    try:
        with db() as c:
            c.execute("SELECT payload->>'event' AS event,count(*) AS n FROM events_v1342 GROUP BY 1")
            counts={r['event']:r['n'] for r in c.fetchall()}
        return jsonify(version='3.13.4.2',enabled=bool(os.getenv('SYNC_WEBHOOK_SECRET')),symbols=sorted(V134_SYMBOLS),counts=counts,mode='receive_only')
    except Exception: return jsonify(error='database unavailable'),503

@app.post('/webhook_v1342/<secret>')
def webhook_v1342(secret):
    expected=os.getenv('SYNC_WEBHOOK_SECRET','')
    if not expected or not hmac.compare_digest(secret,expected): return jsonify(error='unauthorized'),403
    if request.content_length is None or request.content_length>16384: return jsonify(error='invalid payload size'),413
    try:
        d=validate_v134(request.get_json(silent=True))
        with db() as c:
            c.execute('INSERT INTO events_v1342(event_id,signal_id,payload) VALUES (%s,%s,%s::jsonb) ON CONFLICT DO NOTHING RETURNING event_id',(d['event_id'],d['signal_id'],json.dumps(d,allow_nan=False)))
            if not c.fetchone():
                c.execute('SELECT payload FROM events_v1342 WHERE event_id=%s',(d['event_id'],))
                if c.fetchone()['payload']!=d: return jsonify(error='event conflict'),409
                return jsonify(status='duplicate')
        return jsonify(status='accepted',event=d['event'],event_id=d['event_id'],mode='receive_only')
    except (ValueError,TypeError,KeyError,ArithmeticError): return jsonify(error='invalid event'),400
    except Exception: return jsonify(error='processing failed'),503

# V3.13.4.3: opt-in Telegram confirmation; legacy receiver stays receive-only.
import uuid

def v1343_enabled():
    return os.getenv('V1343_ENABLED','0') == '1' and bool(os.getenv('SYNC_WEBHOOK_SECRET') and os.getenv('TELEGRAM_WEBHOOK_SECRET') and os.getenv('RISK_ADMIN_IDS'))

with db() as c:
    c.execute('''CREATE TABLE IF NOT EXISTS confirmations_v1343 (
        signal_id text PRIMARY KEY, token text UNIQUE NOT NULL, payload jsonb NOT NULL,
        status text NOT NULL DEFAULT 'PENDING', ended boolean NOT NULL DEFAULT false,
        confirmed_by text, updated timestamptz DEFAULT now())''')
    c.execute('''CREATE TABLE IF NOT EXISTS events_v1343 (
        event_id text PRIMARY KEY, payload jsonb NOT NULL, delivery text NOT NULL,
        created timestamptz DEFAULT now())''')

# V3.13.4.5.1: isolated confirmation ledger, no portfolio integration yet.
def portfolio_enabled():
    return position_enabled() and os.getenv('PORTFOLIO_INTEGRATION_ENABLED','0') == '1'

def position_enabled():
    return os.getenv('POSITION_CONFIRM_ENABLED','0') == '1'

with db() as c:
    c.execute("ALTER TABLE confirmations_v1343 ADD COLUMN IF NOT EXISTS position_eligible boolean NOT NULL DEFAULT false")
    c.execute("""CREATE TABLE IF NOT EXISTS positions_v13451 (
        signal_id text PRIMARY KEY REFERENCES confirmations_v1343(signal_id),
        position_id text UNIQUE NOT NULL, symbol text NOT NULL, broker text NOT NULL,
        side text NOT NULL, entry numeric NOT NULL, sl numeric NOT NULL,
        lot numeric NOT NULL, risk_usd numeric NOT NULL, multiplier numeric NOT NULL,
        is_test boolean NOT NULL, confirmed_by text NOT NULL,
        created timestamptz NOT NULL DEFAULT now())""")

@app.get('/health/v13451')
def health_v13451():
    with db() as c:
        c.execute('SELECT is_test,count(*) AS n FROM positions_v13451 GROUP BY is_test')
        counts={('test' if r['is_test'] else 'live'):r['n'] for r in c.fetchall()}
    return jsonify(version='3.13.4.5.1',enabled=position_enabled(),counts=counts,portfolio_integration=portfolio_enabled())

@app.get('/health/v134521')
def health_v134521():
    with db() as c:
        c.execute("SELECT count(*) AS n FROM positions_v13451 p JOIN risk_positions r ON r.id=p.position_id WHERE NOT p.is_test")
        linked=c.fetchone()['n']
        c.execute("SELECT count(*) AS n FROM positions_v13451 p JOIN risk_positions r ON r.id=p.position_id WHERE p.is_test")
        test_linked=c.fetchone()['n']
    return jsonify(version='3.13.4.5.2.1',enabled=portfolio_enabled(),linked_live=linked,linked_test=test_linked)

def portfolio_add_confirmed(c, pid, d, lot, k, test):
    if test or not portfolio_enabled(): return None
    c.execute('SELECT pg_advisory_xact_lock(37001)')
    c.execute("INSERT INTO risk_positions (id,symbol,side,entry,sl,qty,multiplier,initial_sl,closed) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,false)",
              (pid,normalize_symbol(d['symbol']),d['direction'],float(d['entry']),float(d['sl']),float(lot),float(k),float(d['sl'])))
    c.execute("SELECT COALESCE(SUM(GREATEST(0,(entry-sl)*CASE WHEN side='BUY' THEN 1 ELSE -1 END)*qty*multiplier),0) AS total FROM risk_positions r WHERE NOT closed AND NOT EXISTS (SELECT 1 FROM positions_v13451 p WHERE p.position_id=r.id AND p.is_test)")
    total=float(c.fetchone()['total'])
    limit=float(os.getenv('PORTFOLIO_RISK_LIMIT','300'))
    if not math.isfinite(limit) or limit<=0: raise ValueError('Invalid portfolio limit')
    status='CHẠM NGƯỠNG' if math.isclose(total,limit,rel_tol=1e-9,abs_tol=1e-8) else 'VƯỢT NGƯỠNG' if total>limit else 'DƯỚI NGƯỠNG'
    return f'Portfolio Risk: ${total:.2f} / ${limit:.2f} | {status}. Không chặn tín hiệu.'

def tg1343(method, payload):
    try:
        r=requests.post(f'https://api.telegram.org/bot{TELEGRAM_TOKEN}/{method}',json=payload,timeout=8)
        return r.ok and r.json().get('ok') is True
    except Exception:
        return False

def v1343_title(d):
    label={1:'M15 đồng pha H1',2:'H1 đồng pha H1',3:'M15 ngược pha H1'}[d['type']]
    return f"{normalize_symbol(d['symbol'])} {d['direction']} – TYPE {d['type']} – {label}"

# V3.13.4.4.3: verified FTMO specifications; USD account.
FTMO_BROKER_SPECS = {
    'XAUUSD': ('XAUUSD',100,'USD',100), 'BTCUSD': ('BTCUSD',1,'USD',5),
    'US100': ('US100.cash',1,'USD',1000), 'JP225': ('JP225.cash',10,'JPY',200),
    'USDJPY': ('USDJPY',100000,'JPY',50), 'EURUSD': ('EURUSD',100000,'USD',50),
    'USOIL': ('USOIL.cash',100,'USD',1000), 'US30': ('US30.cash',1,'USD',1000),
    'GER40': ('GER40.cash',1,'EUR',1000), 'NEARUSD': ('NERUSD',10000,'USD',1),
}

FTMO_FIXED_FX = {'USDJPY': Decimal('150'), 'EURUSD': Decimal('1.10')}

def ftmo_rate(currency, now=None):
    return {'USD': Decimal('1'), 'JPY': Decimal('1') / FTMO_FIXED_FX['USDJPY'], 'EUR': FTMO_FIXED_FX['EURUSD']}[currency]

def ftmo_size(d, now=None):
    symbol = normalize_symbol(d['symbol'])
    broker, size, currency, maximum = FTMO_BROKER_SPECS[symbol]
    e, sl, budget = (Decimal(str(d[k])) for k in ('entry','sl','risk_usd'))
    if any(not x.is_finite() or x<=0 for x in (e,sl,budget)) or d['direction'] not in ('BUY','SELL') or (e-sl)*(1 if d['direction']=='BUY' else -1)<=0:
        raise ValueError('Invalid entry/SL/risk')
    # Preserve existing internal safety caps, also enforce broker maximum.
    cap = min(Decimal(str(maximum)), Decimal(str(MAX_LOT_BY_SYMBOL.get(symbol,MAX_LOT))))
    if not cap.is_finite() or cap<=0: raise ValueError('Invalid cap')
    k = Decimal(size)*ftmo_rate(currency,now)
    step = Decimal('0.01')
    unit_risk = abs(e-sl)*k
    lot = (min(budget/unit_risk,cap)/step).to_integral_value(rounding=ROUND_DOWN)*step
    return broker, lot, lot*unit_risk, k

def v1343_lot(d):
    try:
        broker, lot, risk, k = ftmo_size(d)
        if lot < Decimal('0.01'): return f'FTMO MT5: {broker} | Không đủ lot tối thiểu trong ngân sách.'
        return f'FTMO MT5: {broker}\nLot dự kiến: {lot:.2f} | Risk tại SL: ${risk:.2f}\nTỷ giá cố định USDJPY=150, EURUSD=1.10; chưa gồm phí, spread phát sinh và trượt giá.'
    except (ValueError,KeyError,TypeError,ArithmeticError,AttributeError):
        return 'Dữ liệu broker hoặc Entry/SL không hợp lệ; không đề xuất lot.'

@app.get('/health/v13442')
def health_v13442():
    return jsonify(version='3.13.4.4.3',account_currency='USD',symbols=sorted(FTMO_BROKER_SPECS),fx_mode='fixed',fx={'USDJPY':150.0,'EURUSD':1.10})

@app.get('/health/v1343')
def health_v1343():
    with db() as c:
        c.execute('SELECT status,count(*) AS n FROM confirmations_v1343 GROUP BY status')
        states={r['status']:r['n'] for r in c.fetchall()}
        c.execute('SELECT delivery,count(*) AS n FROM events_v1343 GROUP BY delivery')
        deliveries={r['delivery']:r['n'] for r in c.fetchall()}
    return jsonify(version='3.13.4.3',enabled=v1343_enabled(),states=states,deliveries=deliveries,symbols=sorted(V134_SYMBOLS))

@app.post('/webhook_v1343/<secret>')
def webhook_v1343(secret):
    expected=os.getenv('SYNC_WEBHOOK_SECRET','')
    if not expected or not hmac.compare_digest(secret,expected): return jsonify(error='unauthorized'),403
    if not v1343_enabled(): return jsonify(error='disabled'),503
    if request.content_length is None or request.content_length>16384: return jsonify(error='invalid payload size'),413
    try:
        d=validate_v134(request.get_json(silent=True))
        sid=d['signal_id']; eid=d['event_id']; event=d['event']; message=None; keyboard=None
        with db() as c:
            c.execute('SELECT pg_advisory_xact_lock(371343)')
            c.execute('SELECT payload,delivery FROM events_v1343 WHERE event_id=%s',(eid,))
            old=c.fetchone()
            if old:
                if old['payload']!=d: return jsonify(error='event conflict'),409
                return jsonify(status='duplicate',delivery=old['delivery'])
            c.execute('SELECT * FROM confirmations_v1343 WHERE signal_id=%s FOR UPDATE',(sid,)); p=c.fetchone()
            delivery='suppressed'
            if event=='ENTRY_SIGNAL':
                if p: return jsonify(error='entry already exists'),409
                token=uuid.uuid4().hex
                c.execute('INSERT INTO confirmations_v1343(signal_id,token,payload,position_eligible) VALUES (%s,%s,%s::jsonb,%s)',(sid,token,json.dumps(d),position_enabled()))
                message=f"🔔 {v1343_title(d)}\nEntry: {d['entry']} | SL: {d['sl']}\nRisk mục tiêu: ${d['risk_usd']}\n{v1343_lot(d)}\nChờ xác nhận; chưa đối soát broker.\nID: {token[:12]}"
                keyboard={'inline_keyboard':[[{'text':'ĐÃ VÀO LỆNH','callback_data':'v43:y:'+token},{'text':'BỎ QUA','callback_data':'v43:n:'+token}]]}
            elif not p:
                c.execute('INSERT INTO events_v1343(event_id,payload,delivery) VALUES (%s,%s::jsonb,%s)',(eid,json.dumps(d),'ignored_unknown_entry'))
                return jsonify(status='ignored_unknown_entry',delivery='ignored_unknown_entry',event_id=eid)
            else:
                if any(p['payload'][k]!=d[k] for k in ('entry','sl','risk_usd','risk_distance','symbol','direction','type')): return jsonify(error='entry mismatch'),409
                if p['ended']:
                    c.execute('INSERT INTO events_v1343(event_id,payload,delivery) VALUES (%s,%s::jsonb,%s)',(eid,json.dumps(d),'suppressed'))
                    return jsonify(status='accepted',delivery='suppressed',event_id=eid)
                if event.startswith('TRACKING_ENDED'):
                    c.execute('UPDATE confirmations_v1343 SET ended=true,updated=now() WHERE signal_id=%s',(sid,))
                if p['status']=='CONFIRMED':
                    c.execute('SELECT r.closed FROM positions_v13451 p JOIN risk_positions r ON r.id=p.position_id WHERE p.signal_id=%s',(sid,))
                    linked=c.fetchone()
                    if linked and linked['closed']:
                        c.execute('INSERT INTO events_v1343(event_id,payload,delivery) VALUES (%s,%s::jsonb,%s)',(eid,json.dumps(d),'suppressed'))
                        return jsonify(status='accepted',delivery='suppressed',event_id=eid)
                    rr=(d['current_price']-d['entry'])*(1 if d['direction']=='BUY' else -1)/d['risk_distance']
                    message=f"⚠️ {v1343_title(d)}\n{event} #{d['warning_number']} | Score {d['score']}/100\nGiá: {d['current_price']} | R dự kiến: {rr:+.2f}\nH1: {d['h1_age']} nến\nKhông tự đóng lệnh."
                    if event.startswith('TRACKING_ENDED'): message+='\nĐã kết thúc theo dõi Pine, không đồng nghĩa đóng lệnh.'
            if message: delivery='sending'
            c.execute('INSERT INTO events_v1343(event_id,payload,delivery) VALUES (%s,%s::jsonb,%s)',(eid,json.dumps(d),delivery))
        if message:
            payload={'chat_id':CHAT_ID,'text':message}
            if keyboard: payload['reply_markup']=keyboard
            delivery='sent' if tg1343('sendMessage',payload) else 'delivery_uncertain'
            with db() as c: c.execute('UPDATE events_v1343 SET delivery=%s WHERE event_id=%s',(delivery,eid))
        return jsonify(status='accepted',delivery=delivery,event_id=eid)
    except (ValueError,TypeError,KeyError,ArithmeticError): return jsonify(error='invalid event'),400
    except Exception: return jsonify(error='processing failed'),503

def callback_v1343(q):
    answer='Không có quyền hoặc chức năng chưa bật.'
    receipt=None; remove=False
    m=q.get('message') or {}; uid=str((q.get('from') or {}).get('id'))
    users={x.strip() for x in os.getenv('RISK_ADMIN_IDS','').split(',') if x.strip()}
    match=re.fullmatch(r'v43:([yn]):([a-f0-9]{32})',q.get('data',''))
    if v1343_enabled() and uid in users and str(m.get('chat',{}).get('id'))==str(CHAT_ID) and match:
        action,token=match.groups(); state='CONFIRMED' if action=='y' else 'SKIPPED'
        with db() as c:
            c.execute('SELECT pg_advisory_xact_lock(371343)')
            c.execute('SELECT * FROM confirmations_v1343 WHERE token=%s FOR UPDATE',(token,)); p=c.fetchone()
            if not p: answer='Không tìm thấy tín hiệu.'
            elif p['status']!='PENDING': answer='Đã xử lý: '+p['status']
            elif p['ended']: answer='Đã kết thúc theo dõi.'
            else:
                allowed=True
                if action=='y' and position_enabled():
                    if not p['position_eligible']:
                        allowed=False; answer='Tín hiệu cũ; không tạo vị thế. Có thể bỏ qua.'
                    else:
                        d=p['payload']
                        try:
                            broker,lot,risk,k=ftmo_size(d)
                            if lot<Decimal('0.01'): raise ValueError('min lot')
                        except (ValueError,KeyError,TypeError,ArithmeticError,AttributeError):
                            allowed=False; answer='Không có Lot hợp lệ; chưa ghi nhận vị thế.'
                        if allowed:
                            test=d['source'].upper().startswith('TEST:')
                            pid='P'+token
                            c.execute("""INSERT INTO positions_v13451
                                (signal_id,position_id,symbol,broker,side,entry,sl,lot,risk_usd,multiplier,is_test,confirmed_by)
                                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                                (p['signal_id'],pid,normalize_symbol(d['symbol']),broker,d['direction'],Decimal(str(d['entry'])),Decimal(str(d['sl'])),lot,risk,k,test,uid))
                            portfolio_note=portfolio_add_confirmed(c,pid,d,lot,k,test)
                            receipt=(f"✅ {'TEST – ' if test else ''}ĐÃ GHI NHẬN VỊ THẾ DỰ KIẾN\nID: {pid}\n"
                                     f"{broker} {d['direction']} | Entry: {d['entry']} | SL: {d['sl']}\n"
                                     f"Lot: {lot:.2f} | Risk tại SL: ${risk:.2f}\n"
                                     "Chưa đối soát MT5; chưa gồm phí/trượt giá.\n"
                                     +(portfolio_note or ("TEST: không cộng Portfolio Risk." if test else "Chưa cộng Portfolio Risk.")))
                if allowed:
                    c.execute('UPDATE confirmations_v1343 SET status=%s,confirmed_by=%s,updated=now() WHERE token=%s',(state,uid,token))
                    answer='Đã ghi nhận vị thế dự kiến' if receipt else ('Đã xác nhận theo dõi' if action=='y' else 'Đã bỏ qua')
                    remove=True
            if p and (p['status']!='PENDING' or p['ended']): remove=True
        if remove and isinstance(m.get('message_id'),int):
            lifecycle_remove_keyboard(m['message_id'])
        if receipt: tg1343('sendMessage',{'chat_id':CHAT_ID,'text':receipt})
    tg1343('answerCallbackQuery',{'callback_query_id':q['id'],'text':answer})
    return jsonify(ok=True)



# V3.13.4.5.2.2: immutable confirmation snapshot + canonical risk ledger.
with db() as c:
    c.execute("""CREATE TABLE IF NOT EXISTS position_lifecycle_events (
        event_id bigint PRIMARY KEY, position_id text NOT NULL REFERENCES risk_positions(id),
        action text NOT NULL, old_sl double precision NOT NULL, new_sl double precision NOT NULL,
        old_lot double precision NOT NULL, new_lot double precision NOT NULL,
        old_risk double precision NOT NULL, new_risk double precision NOT NULL,
        changed_by text NOT NULL, created_at timestamptz NOT NULL DEFAULT now())""")
    c.execute("CREATE INDEX IF NOT EXISTS lifecycle_position_idx ON position_lifecycle_events(position_id,created_at)")
    c.execute("""CREATE TABLE IF NOT EXISTS keyboard_cleanup_v134522 (
        message_id bigint PRIMARY KEY, attempts integer NOT NULL DEFAULT 0,
        updated timestamptz NOT NULL DEFAULT now())""")

def lifecycle_risk(p):
    return 0.0 if p['closed'] or p.get('is_test') is True else max(0,(p['entry']-p['sl'])*(1 if p['side']=='BUY' else -1))*p['qty']*p['multiplier']

def lifecycle_record(c,old,new,cmd,uid,update_id):
    c.execute("""INSERT INTO position_lifecycle_events(event_id,position_id,action,old_sl,new_sl,old_lot,new_lot,old_risk,new_risk,changed_by)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",(update_id,old['id'],{'/sl':'SL_UPDATE','/reduce':'REDUCE','/close':'CLOSE'}[cmd],old['sl'],new['sl'],old['qty'],0 if new['closed'] else new['qty'],lifecycle_risk(old),lifecycle_risk(new),uid))

def lifecycle_status(p):
    return 'CLOSED' if p['closed'] else 'PARTIALLY_CLOSED' if p.get('partial') else 'OPEN'

LIFECYCLE_SELECT="""SELECT r.*,p.lot AS initial_lot, p.is_test,
    EXISTS(SELECT 1 FROM position_lifecycle_events e WHERE e.position_id=r.id AND e.action='REDUCE') OR COALESCE(r.qty<p.lot,false) AS partial
    FROM risk_positions r LEFT JOIN positions_v13451 p ON p.position_id=r.id"""

def lifecycle_read(c,cmd,a):
    if len(a)!=(1 if cmd=='/positions' else 2): raise ValueError('Sai cú pháp')
    if cmd=='/history':
        c.execute('SELECT * FROM position_lifecycle_events WHERE position_id=%s ORDER BY created_at DESC,event_id DESC LIMIT 20',(a[1],))
        rows=c.fetchall()
        return 'Lịch sử (20 thay đổi gần nhất, từ V3.13.4.5.2.2):\n'+('\n'.join(f"{r['created_at'].astimezone(TZ):%d/%m %H:%M} {r['action']} | SL {r['old_sl']:g} → {r['new_sl']:g} | Lot {r['old_lot']:g} → {r['new_lot']:g} | Risk ${r['old_risk']:.2f} → ${r['new_risk']:.2f}" for r in rows) or 'Chưa có lịch sử.')
    c.execute(LIFECYCLE_SELECT+(' WHERE NOT r.closed ORDER BY r.id' if cmd=='/positions' else ' WHERE r.id=%s'),() if cmd=='/positions' else (a[1],))
    rows=c.fetchall(); lines=[]
    for p in rows:
        lines.append(html.escape(f"{p['id']} | {p['symbol']} {p['side']} | {lifecycle_status(p)}\nEntry {p['entry']:g} | SL {p['sl']:g} | Lot {0 if p['closed'] else p['qty']:g} | Risk ${lifecycle_risk(p):.2f}"))
    if not lines: return 'Không có vị thế tương ứng.'
    pages=[]; page='V3.13.4.5.2.2 – Vị thế đã nhập, chưa đối soát MT5\n'
    for line in lines:
        if len(page)+len(line)>3500: pages.append(page); page=''
        page+=line+'\n'
    pages.append(page)
    return '\n---PAGE---\n'.join(pages)

def cleanup_keyboard_api(mid):
    try:
        r=requests.post(f'https://api.telegram.org/bot{TELEGRAM_TOKEN}/editMessageReplyMarkup',json={'chat_id':CHAT_ID,'message_id':mid,'reply_markup':{'inline_keyboard':[]}},timeout=8)
        body=r.json()
        return (r.ok and body.get('ok') is True) or (r.status_code==400 and 'message is not modified' in str(body.get('description','')).lower())
    except Exception:
        return False

def lifecycle_remove_keyboard(mid):
    # Record retry intent before calling Telegram; retry on subsequent authorized callbacks.
    try:
        with db() as c:
            c.execute('INSERT INTO keyboard_cleanup_v134522(message_id) VALUES (%s) ON CONFLICT DO NOTHING',(mid,))
            c.execute('SELECT message_id FROM keyboard_cleanup_v134522 ORDER BY updated LIMIT 5')
            ids=[r['message_id'] for r in c.fetchall()]
        for item in ids:
            ok=cleanup_keyboard_api(item)
            with db() as c:
                if ok: c.execute('DELETE FROM keyboard_cleanup_v134522 WHERE message_id=%s',(item,))
                else: c.execute('UPDATE keyboard_cleanup_v134522 SET attempts=attempts+1,updated=now() WHERE message_id=%s',(item,))
    except Exception:
        print('V134522 keyboard cleanup failed',flush=True)

@app.get('/health/v134522')
def health_v134522():
    try:
        with db() as c:
            c.execute(LIFECYCLE_SELECT); rows=c.fetchall()
            counts={'open':0,'partial':0,'closed':0}
            for p in rows: counts[{'OPEN':'open','PARTIALLY_CLOSED':'partial','CLOSED':'closed'}[lifecycle_status(p)]]+=1
            total=sum(lifecycle_risk(p) for p in rows)
            c.execute('SELECT count(*) AS n FROM positions_v13451 p LEFT JOIN risk_positions r ON r.id=p.position_id WHERE NOT p.is_test AND r.id IS NULL'); unlinked=c.fetchone()['n']
            c.execute("SELECT count(*) AS n FROM events_v1343 WHERE delivery='ignored_unknown_entry'"); ignored=c.fetchone()['n']
            c.execute('SELECT count(*) AS n FROM keyboard_cleanup_v134522'); pending=c.fetchone()['n']
        limit=float(os.getenv('PORTFOLIO_RISK_LIMIT','300'))
        return jsonify(version='3.13.4.5.2.2',enabled=portfolio_enabled(),database='connected',positions=counts,portfolio={'risk_usd':round(total,2),'limit_usd':limit,'status':'AT_LIMIT' if math.isclose(total,limit,rel_tol=1e-9,abs_tol=1e-8) else 'ABOVE_LIMIT' if total>limit else 'BELOW_LIMIT'},integrity={'linked_test':sum(p['is_test'] is True for p in rows),'unlinked_live':unlinked},ignored_unknown_entry=ignored,keyboard_cleanup_pending=pending)
    except Exception:
        return jsonify(version='3.13.4.5.2.2',database='unavailable'),503

@app.get('/health/v4')
def health_v4():
    response=health_v134522()
    if isinstance(response,tuple):
        return jsonify(version=RELEASE_VERSION,database='unavailable'),503
    data=response.get_json()
    data['version']=RELEASE_VERSION
    data['signal_enabled']=v1343_enabled()
    data['position_enabled']=position_enabled()
    data['integrity_ok']=not any(data['integrity'].values())
    return jsonify(data)

if __name__ == '__main__':
    # Render cần đọc PORT từ biến môi trường
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port)
