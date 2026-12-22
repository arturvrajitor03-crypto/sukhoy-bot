
import os
import time
import threading
import logging
import requests
import pandas as pd
from datetime import datetime
from zoneinfo import ZoneInfo
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from telegram import ReplyKeyboardMarkup
from telegram import Bot

# =========================
# GOLD AI PRO 19.0
# =========================

TOKEN = (
    os.getenv("BOT_TOKEN")
    or os.getenv("TELEGRAM_BOT_TOKEN")
    or os.getenv("TELEGRAM_TOKEN")
)

SYMBOL = os.getenv("BYBIT_SYMBOL", "XAUUSDT")
CATEGORY = os.getenv("BYBIT_CATEGORY", "linear")
SCAN_SECONDS = 300
COOLDOWN = 1800

logging.basicConfig(level=logging.INFO)

API = "https://api.bybit.com"
SESSION = requests.Session()
SESSION.headers.update({"User-Agent": "GoldAIPro19"})

KEYBOARD = ReplyKeyboardMarkup(
    [
        ["📊 СИГНАЛ", "🚀 ИМПУЛЬС"],
        ["💰 ЦЕНА", "📡 СТАТУС"],
        ["🔄 ТРЕНД", "❓ ПОЧЕМУ НЕТ СИГНАЛА"],
        ["🔔 АВТОСИГНАЛЫ", "🛑 СТОП"],
    ],
    resize_keyboard=True
)

CHATS = set()
LAST_SIGNAL = {}
LAST_CANDLE = {}
LOCK = threading.Lock()


# =========================
# BYBIT DATA
# =========================

def get_candles(interval="5", limit=300):
    errors = []

    for url in [
        "https://api.bybit.com",
        "https://api.bytick.com"
    ]:
        try:
            r = SESSION.get(
                url + "/v5/market/kline",
                params={
                    "category": CATEGORY,
                    "symbol": SYMBOL,
                    "interval": interval,
                    "limit": limit
                },
                timeout=15
            )

            r.raise_for_status()
            data = r.json()

            if data.get("retCode") != 0:
                errors.append(data.get("retMsg"))
                continue

            rows = data["result"]["list"]

            if not rows:
                continue

            df = pd.DataFrame(
                rows,
                columns=[
                    "time", "open", "high",
                    "low", "close", "volume", "turnover"
                ]
            )

            for c in ["open", "high", "low", "close", "volume"]:
                df[c] = pd.to_numeric(df[c])

            df["time"] = pd.to_datetime(
                pd.to_numeric(df["time"]),
                unit="ms",
                utc=True
            )

            df = df.sort_values("time")
            df = df.drop_duplicates("time")
            df = df.reset_index(drop=True)

            return df

        except Exception as e:
            errors.append(str(e))

    raise RuntimeError("Bybit data error: " + " | ".join(errors))


# =========================
# INDICATORS
# =========================

def indicators(df):
    df = df.copy()

    df["ema20"] = df.close.ewm(span=20).mean()
    df["ema50"] = df.close.ewm(span=50).mean()
    df["ema200"] = df.close.ewm(span=200).mean()

    delta = df.close.diff()

    gain = delta.clip(lower=0).ewm(alpha=1/14).mean()
    loss = (-delta.clip(upper=0)).ewm(alpha=1/14).mean()

    df["rsi"] = 100 - 100 / (
        1 + gain / loss.replace(0, float("nan"))
    )

    previous = df.close.shift()

    tr = pd.concat([
        df.high - df.low,
        (df.high - previous).abs(),
        (df.low - previous).abs()
    ], axis=1).max(axis=1)

    df["atr"] = tr.ewm(alpha=1/14).mean()

    return df


def market():
    m5 = indicators(get_candles("5", 300))
    m15 = indicators(get_candles("15", 300))
    h1 = indicators(get_candles("60", 300))

    # Latest completed candle
    r = m5.iloc[-2]
    p = m5.iloc[-3]

    m = m15.iloc[-2]
    h = h1.iloc[-2]

    age = (
        pd.Timestamp.now(tz="UTC") - r.time
    ).total_seconds() / 60

    if age > 10:
        raise RuntimeError("Нет свежей свечи")

    return r, p, m, h, age


# =========================
# SIGNAL ANALYSIS
# =========================

def analysis(impulse=False):
    r, p, m, h, age = market()

    price = float(r.close)
    atr = float(r.atr)
    rsi = float(r.rsi)

    if atr <= 0:
        return "WAIT", "ATR недоступен", price

    buy_trend = (
        h.close > h.ema50 > h.ema200
        and m.close > m.ema50
    )

    sell_trend = (
        h.close < h.ema50 < h.ema200
        and m.close < m.ema50
    )

    buy = (
        buy_trend
        and r.close > r.open
        and r.close > p.high
        and rsi > 51
        and rsi < 70
    )

    sell = (
        sell_trend
        and r.close < r.open
        and r.close < p.low
        and rsi < 49
        and rsi > 30
    )

    if impulse:
        buy = buy_trend and r.close > m.high and r.close > r.open and rsi < 75
        sell = sell_trend and r.close < m.low and r.close < r.open and rsi > 25

    if buy:
        return "BUY", "Подтверждение роста", price

    if sell:
        return "SELL", "Подтверждение падения", price

    return "WAIT", "Нет подтверждённого входа", price


# =========================
# SIGNAL MESSAGE
# =========================

def signal_text(impulse=False):
    side, reason, entry = analysis(impulse)

    if side == "WAIT":
        return (
            "🟡 WAIT\n"
            f"Цена: {entry:.2f}\n"
            f"Причина: {reason}\n"
            "Вход не подтверждён."
        )

    _, _, m, h, _ = market()

    r, p, _, _, _ = market()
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

    return (
        f"{'🟢' if side == 'BUY' else '🔴'} "
        f"{'ИМПУЛЬС ' if impulse else ''}{side} XAUUSD.s\n\n"
        f"Цена Bybit: {entry:.2f}\n"
        "⚠️ Цена CFD может отличаться\n\n"
        f"ВХОД: {entry:.2f}\n"
        f"SL: {sl:.2f}\n"
        f"TP1: {tp1:.2f}\n"
        f"TP2: {tp2:.2f}\n"
        f"TP3: {tp3:.2f}\n\n"
        f"RSI: {r.rsi:.1f}\n"
        f"Причина: {reason}\n"
        "Сигнал не гарантирует прибыль."
    )


# =========================
# TELEGRAM
# =========================

def send(chat, text):
    bot.send_message(
        chat_id=chat,
        text=text,
        reply_markup=KEYBOARD
    )


def handle(chat, text):
    if text == "/start":
        CHATS.add(chat)
        send(chat, "🥇 GOLD AI PRO 19.0\nАвтосигналы включены.")
        return

    if text in ["/stop", "🛑 СТОП"]:
        CHATS.discard(chat)
        send(chat, "Автосигналы остановлены.")
        return

    if text in ["/signal", "📊 СИГНАЛ"]:
        send(chat, signal_text())
        return

    if text in ["/impulse", "🚀 ИМПУЛЬС"]:
        send(chat, signal_text(True))
        return

    if text in ["/price", "💰 ЦЕНА"]:
        df = get_candles("5", 10)
        send(chat, f"💰 Bybit {SYMBOL}\nЦена: {df.close.iloc[-1]:.2f}")
        return

    if text in ["/status", "📡 СТАТУС"]:
        r, p, m, h, age = market()

        trend = "BUY" if h.close > h.ema200 else "SELL"

        send(
            chat,
            f"📡 СТАТУС\n"
            f"Тренд H1: {trend}\n"
            f"RSI: {r.rsi:.1f}\n"
            f"Цена: {r.close:.2f}\n"
            f"Возраст свечи: {age:.1f} мин"
        )
        return

    if text in ["/trend", "🔄 ТРЕНД"]:
        r, p, m, h, age = market()

        send(
            chat,
            f"🔄 ТРЕНД\n"
            f"H1: {'BUY' if h.close > h.ema200 else 'SELL'}\n"
            f"M15: {'BUY' if m.close > m.ema50 else 'SELL'}\n"
            f"Цена: {r.close:.2f}"
        )
        return

    if text in ["/why", "❓ ПОЧЕМУ НЕТ СИГНАЛА"]:
        send(chat, signal_text())
        return

    if text in ["/auto", "🔔 АВТОСИГНАЛЫ"]:
        CHATS.add(chat)
        send(chat, "🔔 Автосигналы включены.")
        return

    send(chat, "Нажми кнопку меню.")


# =========================
# AUTO SIGNAL LOOP
# =========================

def auto_loop():
    while True:
        try:
            side, reason, price = analysis()

            if side in ["BUY", "SELL"]:
                r, p, m, h, age = market()

                candle = str(r.time)

                with LOCK:
                    last = LAST_SIGNAL.get(side, 0)
                    previous_candle = LAST_CANDLE.get(side)

                    if (
                        time.time() - last >= COOLDOWN
                        and candle != previous_candle
                    ):
                        LAST_SIGNAL[side] = time.time()
                        LAST_CANDLE[side] = candle
                        chats = list(CHATS)

                    else:
                        chats = []

                if chats:
                    message = signal_text()

                    for chat in chats:
                        try:
                            send(chat, message)
                        except Exception:
                            logging.exception("Telegram send error")

        except Exception:
            logging.exception("Auto loop error")

        time.sleep(SCAN_SECONDS)


# =========================
# HEALTH CHECK FOR RENDER
# =========================

def health():
    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"GOLD AI PRO OK")

        def log_message(self, *args):
            pass

    ThreadingHTTPServer(
        ("0.0.0.0", int(os.getenv("PORT", "10000"))),
        H
    ).serve_forever()


# =========================
# START
# =========================

if __name__ == "__main__":
    if not TOKEN:
        raise SystemExit("BOT_TOKEN is missing")

    bot = Bot(TOKEN)

    threading.Thread(
        target=health,
        daemon=True
    ).start()

    threading.Thread(
        target=auto_loop,
        daemon=True
    ).start()

    print("GOLD AI PRO 19.0 STARTED")

    offset = None

    while True:
        try:
            updates = bot.get_updates(
                offset=offset,
                timeout=25
            )

            for update in updates:
                offset = update.update_id + 1

                if update.message and update.message.text:
                    chat = update.message.chat.id
                    text = update.message.text.strip()

                    try:
                        handle(chat, text)
                    except Exception as e:
                        logging.exception("Command error")
                        send(chat, f"Ошибка анализа: {e}")

        except Exception:
            logging.exception("Telegram polling error")
            time.sleep(5)
