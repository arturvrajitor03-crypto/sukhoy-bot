
import os
import time
import json
import logging
import threading
import requests
import pandas as pd
from pathlib import Path
from datetime import datetime
from zoneinfo import ZoneInfo
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# ==================================================
# GOLD AI PRO 19.1
# Python 3.11 | Render | Telegram | Bybit public API
# ==================================================

VERSION = "19.1"

TOKEN = (
    os.getenv("BOT_TOKEN")
    or os.getenv("TELEGRAM_BOT_TOKEN")
    or os.getenv("TELEGRAM_TOKEN")
    or ""
)

SYMBOL = os.getenv("BYBIT_SYMBOL", "XAUUSDT")
CATEGORY = os.getenv("BYBIT_CATEGORY", "linear")

SCAN_SECONDS = int(os.getenv("SCAN_SECONDS", "300"))
COOLDOWN_SECONDS = 1800
MAX_SIGNAL_AGE = 10
MIN_ATR = 0.01

BASES = [
    "https://api.bybit.com",
    "https://api.bytick.com",
]

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s"
)

ROOT = Path(__file__).resolve().parent
SUBS_FILE = ROOT / "subs.json"

LOCK = threading.Lock()
CHATS = set()
LAST_SIGNAL = {}
LAST_CANDLE = {}

SESSION = requests.Session()
SESSION.headers.update({
    "User-Agent": "GOLD-AI-PRO-19.1",
    "Accept": "application/json"
})

KEYBOARD = {
    "keyboard": [
        [{"text": "📊 СИГНАЛ"}, {"text": "🚀 ИМПУЛЬС"}],
        [{"text": "💰 ЦЕНА"}, {"text": "📡 СТАТУС"}],
        [{"text": "📰 НОВОСТИ"}, {"text": "🔄 ТРЕНД"}],
        [{"text": "❓ ПОЧЕМУ НЕТ СИГНАЛА"},
         {"text": "📈 СТАТИСТИКА"}],
        [{"text": "🔔 АВТОСИГНАЛЫ"}, {"text": "🛑 СТОП"}]
    ],
    "resize_keyboard": True
}

# ==================================================
# TELEGRAM
# ==================================================

TG = f"https://api.telegram.org/bot{TOKEN}"


def tg(method, data=None, timeout=30):
    r = requests.post(
        f"{TG}/{method}",
        json=data or {},
        timeout=timeout
    )
    r.raise_for_status()

    result = r.json()

    if not result.get("ok"):
        raise RuntimeError(str(result))

    return result.get("result")


def send(chat, text):
    try:
        tg("sendMessage", {
            "chat_id": chat,
            "text": str(text)[:4000],
            "reply_markup": KEYBOARD
        })
    except Exception:
        logging.exception("Telegram send failed")


def send_all(text):
    with LOCK:
        chats = list(CHATS)

    for chat in chats:
        send(chat, text)


def load_subs():
    global CHATS

    try:
        if SUBS_FILE.exists():
            data = json.loads(SUBS_FILE.read_text())
            CHATS = set(int(x) for x in data)
    except Exception:
        logging.exception("Subs load error")


def save_subs():
    try:
        SUBS_FILE.write_text(
            json.dumps(sorted(CHATS))
        )
    except Exception:
        logging.exception("Subs save error")


def subscribe(chat):
    with LOCK:
        CHATS.add(int(chat))
        save_subs()


def unsubscribe(chat):
    with LOCK:
        CHATS.discard(int(chat))
        save_subs()


# ==================================================
# BYBIT API
# ==================================================

def bybit_get(path, params):
    errors = []

    for base in BASES:
        try:
            r = SESSION.get(
                base + path,
                params=params,
                timeout=15
            )

            if r.status_code in (403, 451):
                errors.append(
                    f"{base}: HTTP {r.status_code}"
                )
                continue

            r.raise_for_status()
            j = r.json()

            if j.get("retCode") != 0:
                errors.append(
                    str(j.get("retMsg", "API error"))
                )
                continue

            return j["result"]

        except Exception as e:
            errors.append(str(e))

    raise RuntimeError(
        "Bybit data unavailable: " + " | ".join(errors)
    )


def candles(interval="5", limit=300):
    result = bybit_get(
        "/v5/market/kline",
        {
            "category": CATEGORY,
            "symbol": SYMBOL,
            "interval": interval,
            "limit": limit
        }
    )

    rows = result.get("list", [])

    if not rows:
        raise RuntimeError("Bybit returned no candles")

    df = pd.DataFrame(
        rows,
        columns=[
            "time", "open", "high", "low",
            "close", "volume", "turnover"
        ]
    )

    for col in [
        "open", "high", "low", "close", "volume"
    ]:
        df[col] = pd.to_numeric(
            df[col], errors="coerce"
        )

    df["time"] = pd.to_datetime(
        pd.to_numeric(df["time"]),
        unit="ms",
        utc=True
    )

    df = (
        df.dropna()
        .sort_values("time")
        .drop_duplicates("time")
        .reset_index(drop=True)
    )

    return df


# ==================================================
# INDICATORS
# ==================================================

def indicators(df):
    df = df.copy()

    df["ema20"] = df.close.ewm(
        span=20, adjust=False
    ).mean()

    df["ema50"] = df.close.ewm(
        span=50, adjust=False
    ).mean()

    df["ema200"] = df.close.ewm(
        span=200, adjust=False
    ).mean()

    delta = df.close.diff()

    gain = delta.clip(lower=0).ewm(
        alpha=1/14, adjust=False
    ).mean()

    loss = (-delta.clip(upper=0)).ewm(
        alpha=1/14, adjust=False
    ).mean()

    rs = gain / loss.replace(0, float("nan"))

    df["rsi"] = 100 - 100 / (1 + rs)

    prev = df.close.shift()

    tr = pd.concat([
        df.high - df.low,
        (df.high - prev).abs(),
        (df.low - prev).abs()
    ], axis=1).max(axis=1)

    df["atr"] = tr.ewm(
        alpha=1/14, adjust=False
    ).mean()

    up = df.high.diff()
    down = -df.low.diff()

    plus = pd.Series(
        [max(float(x), 0) if x > y else 0
         for x, y in zip(up.fillna(0), down.fillna(0))],
        index=df.index
    )

    minus = pd.Series(
        [max(float(y), 0) if y > x else 0
         for x, y in zip(up.fillna(0), down.fillna(0))],
        index=df.index
    )

    pdi = 100 * plus.ewm(
        alpha=1/14, adjust=False
    ).mean() / df.atr.replace(0, float("nan"))

    mdi = 100 * minus.ewm(
        alpha=1/14, adjust=False
    ).mean() / df.atr.replace(0, float("nan"))

    dx = 100 * (pdi - mdi).abs() / (
        pdi + mdi
    ).replace(0, float("nan"))

    df["adx"] = dx.ewm(
        alpha=1/14, adjust=False
    ).mean()

    df["range_hi"] = df.high.shift(1).rolling(20).max()
    df["range_lo"] = df.low.shift(1).rolling(20).min()

    return df


# ==================================================
# MARKET ANALYSIS
# ==================================================

def market():
    m5 = indicators(candles("5", 300))
    m15 = indicators(candles("15", 300))
    h1 = indicators(candles("60", 300))

    r = m5.iloc[-2]
    p = m5.iloc[-3]

    m = m15.iloc[-2]
    h = h1.iloc[-2]

    age = (
        pd.Timestamp.now(tz="UTC") - r.time
    ).total_seconds() / 60

    return r, p, m, h, age


def trend(r, m, h):
    buy = (
        h.close > h.ema50 > h.ema200
        and h.ema50 > h.ema50.shift(1)
        and m.close > m.ema50
        and m.ema50 > m.ema50.shift(1)
    )

    sell = (
        h.close < h.ema50 < h.ema200
        and h.ema50 < h.ema50.shift(1)
        and m.close < m.ema50
        and m.ema50 < m.ema50.shift(1)
    )

    if buy:
        return "BUY"

    if sell:
        return "SELL"

    return "NEUTRAL"


def analyze(impulse=False):
    r, p, m, h, age = market()

    price = float(r.close)

    if age > MAX_SIGNAL_AGE:
        return "WAIT", "Свеча устарела", price, None

    if pd.isna(r.atr) or r.atr < MIN_ATR:
        return "WAIT", "ATR недоступен", price, None

    if pd.isna(h.ema200) or pd.isna(m.ema200):
        return "WAIT", "Недостаточно истории", price, None

    bias = trend(r, m, h)

    if r.adx < 18 or m.adx < 18:
        return "WAIT", "Слабый тренд / флэт", price, None

    body = abs(r.close - r.open)
    candle_range = max(r.high - r.low, 0.000001)

    buy = (
        bias == "BUY"
        and r.close > p.high
        and r.close > r.open
        and r.rsi > 51
        and r.rsi < 68
        and body >= candle_range * 0.4
    )

    sell = (
        bias == "SELL"
        and r.close < p.low
        and r.close < r.open
        and r.rsi < 49
        and r.rsi > 32
        and body >= candle_range * 0.4
    )

    if impulse:
        buy = (
            bias == "BUY"
            and r.close > r.range_hi
            and r.close > r.open
            and r.rsi < 75
        )

        sell = (
            bias == "SELL"
            and r.close < r.range_lo
            and r.close < r.open
            and r.rsi > 25
        )

    if buy:
        return "BUY", "Подтверждение роста", price, r

    if sell:
        return "SELL", "Подтверждение падения", price, r

    return "WAIT", "Нет подтверждённого входа", price, r


# ==================================================
# SIGNAL LEVELS
# ==================================================

def levels(side, entry, r):
    atr = float(r.atr)

    risk = atr * 1.5

    if side == "BUY":
        sl = entry - risk
        tp1 = entry + risk
        tp2 = entry + risk * 2
        tp3 = entry + risk * 3

    else:
        sl = entry + risk
        tp1 = entry - risk
        tp2 = entry - risk * 2
        tp3 = entry - risk * 3

    return sl, tp1, tp2, tp3


def signal_text(impulse=False):
    side, reason, entry, r = analyze(impulse)

    if side == "WAIT":
        return (
            "🟡 WAIT\n"
            f"Цена Bybit: {entry:.2f}\n"
            f"Причина: {reason}\n"
            "Вход не подтверждён."
        )

    sl, tp1, tp2, tp3 = levels(
        side, entry, r
    )

    return (
        f"{'🟢' if side == 'BUY' else '🔴'} "
        f"{'ИМПУЛЬС ' if impulse else ''}"
        f"{side} XAUUSD.s\n\n"
        f"ВХОД: {entry:.2f}\n"
        f"SL: {sl:.2f}\n"
        f"TP1: {tp1:.2f}\n"
        f"TP2: {tp2:.2f}\n"
        f"TP3: {tp3:.2f}\n\n"
        f"RSI: {r.rsi:.1f}\n"
        f"ADX: {r.adx:.1f}\n"
        f"Причина: {reason}\n\n"
        f"Источник: Bybit {SYMBOL}\n"
        "⚠️ CFD XAUUSD.s может отличаться.\n"
        "Сигнал не гарантирует прибыль."
    )


# ==================================================
# NEWS
# ==================================================

def news_text():
    import xml.etree.ElementTree as ET

    feeds = [
        "https://www.forexlive.com/feed/news",
        "https://feeds.marketwatch.com/marketwatch/topstories/",
        "https://www.federalreserve.gov/feeds/press_all.xml"
    ]

    words = [
        "gold", "fed", "inflation", "cpi",
        "powell", "dollar", "interest rate",
        "nonfarm", "payroll", "fomc", "gdp"
    ]

    items = []

    for url in feeds:
        try:
            r = SESSION.get(url, timeout=10)
            r.raise_for_status()

            root = ET.fromstring(r.content)

            for item in root.iter("item"):
                title = (
                    item.findtext("title") or ""
                ).strip()

                low = title.lower()

                if title and any(w in low for w in words):
                    items.append(title)

        except Exception:
            logging.warning("News feed failed: %s", url)

    unique = list(dict.fromkeys(items))

    if not unique:
        return "📰 Новости временно недоступны."

    return "📰 НОВОСТИ\n\n" + "\n".join(
        "• " + x for x in unique[:8]
    )


# ==================================================
# TELEGRAM COMMANDS
# ==================================================

def handle(chat, text):
    if text == "/start":
        subscribe(chat)

        send(
            chat,
            "🥇 GOLD AI PRO 19.1\n"
            "Бот запущен.\n"
            "Автосигналы включены.\n"
            "Источник: Bybit XAUUSDT reference."
        )
        return

    if text in ["/stop", "🛑 СТОП"]:
        unsubscribe(chat)
        send(chat, "🔕 Автосигналы выключены.")
        return

    if text in ["/signal", "📊 СИГНАЛ"]:
        send(chat, "⏳ Анализ рынка...")
        send(chat, signal_text())
        return

    if text in ["/impulse", "🚀 ИМПУЛЬС"]:
        send(chat, "⏳ Анализ импульса...")
        send(chat, signal_text(True))
        return

    if text in ["/price", "💰 ЦЕНА"]:
        df = candles("5", 10)

        send(
            chat,
            f"💰 Bybit {SYMBOL}\n"
            f"Цена: {df.close.iloc[-1]:.2f}\n"
            "Это reference price, CFD может отличаться."
        )
        return

    if text in ["/status", "📡 СТАТУС"]:
        r, p, m, h, age = market()

        send(
            chat,
            f"📡 СТАТУС\n"
            f"Тренд H1/M15: {trend(r,m,h)}\n"
            f"Цена: {r.close:.2f}\n"
            f"RSI: {r.rsi:.1f}\n"
            f"ADX M5/M15: {r.adx:.1f}/{m.adx:.1f}\n"
            f"Возраст свечи: {age:.1f} мин"
        )
        return

    if text in ["/trend", "🔄 ТРЕНД"]:
        r, p, m, h, age = market()

        send(
            chat,
            f"🔄 ТРЕНД\n"
            f"H1/M15: {trend(r,m,h)}\n"
            f"Цена: {r.close:.2f}\n"
            f"EMA20: {r.ema20:.2f}\n"
            f"EMA50 M15: {m.ema50:.2f}\n"
            f"EMA200 H1: {h.ema200:.2f}"
        )
        return

    if text in [
        "/why", "❓ ПОЧЕМУ НЕТ СИГНАЛА"
    ]:
        side, reason, price, r = analyze()

        send(
            chat,
            f"❓ ПОЧЕМУ НЕТ СИГНАЛА\n"
            f"Цена: {price:.2f}\n"
            f"Результат: {side}\n"
            f"Причина: {reason}"
        )
        return

    if text in ["/news", "📰 НОВОСТИ"]:
        send(chat, news_text())
        return

    if text in ["/auto", "🔔 АВТОСИГНАЛЫ"]:
        subscribe(chat)
        send(chat, "🔔 Автосигналы включены.")
        return

    if text in ["/stats", "📈 СТАТИСТИКА"]:
        send(
            chat,
            f"📈 GOLD AI PRO {VERSION}\n"
            f"Подписчиков: {len(CHATS)}\n"
            f"Сканирование: {SCAN_SECONDS} секунд\n"
            f"Источник: Bybit {SYMBOL}"
        )
        return

    send(chat, "Нажми кнопку меню.")


# ==================================================
# AUTO SIGNAL LOOP
# ==================================================

def auto_loop():
    while True:
        try:
            side, reason, price, r = analyze()

            if side in ["BUY", "SELL"] and r is not None:

                candle = str(r.time)

                with LOCK:
                    last = LAST_SIGNAL.get(side, 0)
                    old_candle = LAST_CANDLE.get(side)

                    allowed = (
                        time.time() - last >= COOLDOWN_SECONDS
                        and candle != old_candle
                    )

                    if allowed:
                        LAST_SIGNAL[side] = time.time()
                        LAST_CANDLE[side] = candle

                if allowed:
                    send_all(signal_text())

        except Exception:
            logging.exception("Auto signal error")

        time.sleep(SCAN_SECONDS)


# ==================================================
# RENDER HEALTH
# ==================================================

def health():
    class Handler(BaseHTTPRequestHandler):

        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"GOLD AI PRO 19.1 OK")

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(
        ("0.0.0.0", int(os.getenv("PORT", "10000"))),
        Handler
    )

    server.serve_forever()


# ==================================================
# MAIN TELEGRAM POLLING
# ==================================================

def main():
    if not TOKEN:
        raise SystemExit("BOT_TOKEN missing")

    load_subs()

    threading.Thread(
        target=health,
        daemon=True
    ).start()

    threading.Thread(
        target=auto_loop,
        daemon=True
    ).start()

    logging.info("GOLD AI PRO %s started", VERSION)

    offset = None

    while True:
        try:
            r = requests.get(
                f"{TG}/getUpdates",
                params={
                    "timeout": 25,
                    "offset": offset
                },
                timeout=35
            )

            r.raise_for_status()

            data = r.json()

            if not data.get("ok"):
                logging.error("Telegram error: %s", data)
                time.sleep(5)
                continue

            for update in data.get("result", []):
                offset = update["update_id"] + 1

                message = update.get("message") or {}

                if not message:
                    continue

                if not message.get("text"):
                    continue

                chat = message["chat"]["id"]
                text = message["text"].strip()

                try:
                    handle(chat, text)

                except Exception as e:
                    logging.exception("Command error")

                    send(
                        chat,
                        "❌ Ошибка анализа.\n"
                        f"{str(e)[:1000]}"
                    )

        except Exception:
            logging.exception("Telegram polling failed")
            time.sleep(5)


if __name__ == "__main__":
    main()
