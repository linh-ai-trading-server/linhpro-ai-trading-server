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

# ==========================================
# CẤU HÌNH
# ==========================================
TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN", "DÁN_TOKEN_CỦA_BẠN")
CHAT_ID = os.environ.get("CHAT_ID", "DÁN_CHAT_ID_CỦA_BẠN")

RISK_USD = float(os.environ.get("RISK_USD", 100))
MAX_LOT = float(os.environ.get("MAX_LOT", 3.0))        # Trần volume an toàn (chỉnh theo vốn của bạn)
MIN_RISK_ATR = float(os.environ.get("MIN_RISK_ATR", 0.3))  # SL tối thiểu = 0.3 x ATR, gần hơn thì bỏ tín hiệu

# Tỷ giá quy đổi sang USD (chỉnh bằng biến môi trường trên Render khi tỷ giá lệch nhiều)
USDJPY = float(os.environ.get("USDJPY", 159.3))
EURUSD = float(os.environ.get("EURUSD", 1.16))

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
