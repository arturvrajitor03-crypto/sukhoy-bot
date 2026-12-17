
import os
import time
import json
import logging
import requests
from pathlib import Path
from datetime import datetime, timezone

# ======================================
# GOLD AI PRO 16.0
# FREE BYBIT DATA
# Telegram signal bot
# ======================================

TOKEN = os.getenv("TELEGRAM_TOKEN", "ВСТАВЬ_ТОКЕН")
CHAT_ID = os.getenv("CHAT_ID", "ВСТАВЬ_CHAT_ID")

SYMBOL = "XAUUSDT"
CATEGORY = "linear"

SCAN_SECONDS = 60
STATE_FILE = Path("gold_state.json")

BASE = "https://api.bybit.com/v5/market"

session = requests.Session()
session.headers.update({
    "User-Agent": "GOLD-AI-PRO-16"
})

logging.basicConfig(level=logging.INFO)

# ======================================
# TELEGRAM
# ======================================

def send(text):

    response = session.post(
        f"https://api.telegram.org/bot{TOKEN}/sendMessage",
        json={
            "chat_id": CHAT_ID,
            "text": text,
            "reply_markup": {
                "keyboard": [
                    [{"text": "📊 СИГНАЛ"}],
                    [{"text": "📈 СТАТУС"}],
                    [{"text": "ℹ️ ПОМОЩЬ"}]
                ],
                "resize_keyboard": True
            }
        },
        timeout=15
    )

    response.raise_for_status()

    data = response.json()

    if not data.get("ok"):
        raise RuntimeError(str(data))


def updates(offset):

    response = session.get(
        f"https://api.telegram.org/bot{TOKEN}/getUpdates",
        params={
            "offset": offset,
            "timeout": 5
        },
        timeout=15
    )

    response.raise_for_status()

    return response.json().get("result", [])


# ======================================
# MARKET DATA
# ======================================

def candles(interval):

    response = session.get(
        BASE + "/kline",
        params={
            "category": CATEGORY,
            "symbol": SYMBOL,
            "interval": interval,
            "limit": 200
        },
        timeout=15
    )

    response.raise_for_status()

    data = response.json()

    if data.get("retCode") != 0:
        raise RuntimeError(data.get("retMsg"))

    rows = sorted(
        data["result"]["list"],
        key=lambda x: int(x[0])
    )

    now = int(time.time() * 1000)
    duration = int(interval) * 60000

    result = []

    for row in rows:

        start = int(row[0])

        if start + duration > now:
            continue

        result.append({
            "time": start,
            "open": float(row[1]),
            "high": float(row[2]),
            "low": float(row[3]),
            "close": float(row[4])
        })

    if len(result) < 100:
        raise RuntimeError("Недостаточно свечей")

    return result


def ticker():

    response = session.get(
        BASE + "/tickers",
        params={
            "category": CATEGORY,
            "symbol": SYMBOL
        },
        timeout=15
    )

    response.raise_for_status()

    data = response.json()

    if data.get("retCode") != 0:
        raise RuntimeError(data.get("retMsg"))

    items = data["result"]["list"]

    if not items:
        raise RuntimeError("Нет цены")

    price = float(items[0]["lastPrice"])

    timestamp = int(data["time"])

    age = (int(time.time() * 1000) - timestamp) / 1000

    if age > 60 or age < -5:
        raise RuntimeError("Устаревшая котировка")

    return price


# ======================================
# INDICATORS
# ======================================

def ema(values, period):

    alpha = 2 / (period + 1)

    result = [values[0]]

    for value in values[1:]:

        result.append(
            alpha * value + (1 - alpha) * result[-1]
        )

    return result


def rsi(values, period=14):

    gains = []
    losses = []

    for i in range(1, len(values)):

        diff = values[i] - values[i - 1]

        gains.append(max(diff, 0))
        losses.append(max(-diff, 0))

    gain = sum(gains[:period]) / period
    loss = sum(losses[:period]) / period

    for i in range(period, len(gains)):

        gain = (gain * (period - 1) + gains[i]) / period
        loss = (loss * (period - 1) + losses[i]) / period

    if loss == 0:
        return 100

    return 100 - 100 / (1 + gain / loss)


def atr(data, period=14):

    values = []

    for i in range(1, len(data)):

        c = data[i]
        previous = data[i - 1]["close"]

        values.append(max(
            c["high"] - c["low"],
            abs(c["high"] - previous),
            abs(c["low"] - previous)
        ))

    if len(values) < period:
        raise RuntimeError("ATR недоступен")

    return sum(values[-period:]) / period


# ======================================
# ANALYSIS
# ======================================

def analyze():

    m15 = candles("15")
    h1 = candles("60")

    price = ticker()

    close15 = [x["close"] for x in m15]
    close1h = [x["close"] for x in h1]

    e20 = ema(close15, 20)
    e50 = ema(close15, 50)

    h20 = ema(close1h, 20)
    h50 = ema(close1h, 50)

    current_rsi = rsi(close15)
    volatility = atr(m15)

    trend_up = (
        h20[-1] > h50[-1]
        and e20[-1] > e50[-1]
    )

    trend_down = (
        h20[-1] < h50[-1]
        and e20[-1] < e50[-1]
    )

    previous_high = max(
        x["high"] for x in m15[-4:-1]
    )

    previous_low = min(
        x["low"] for x in m15[-4:-1]
    )

    direction = "WAIT"
    reason = "Нет подтверждения"

    if (
        trend_up
        and current_rsi >= 52
        and current_rsi <= 68
        and close15[-1] > previous_high
    ):

        direction = "BUY"
        reason = "Подтверждён восходящий тренд"

    elif (
        trend_down
        and current_rsi >= 32
        and current_rsi <= 48
        and close15[-1] < previous_low
    ):

        direction = "SELL"
        reason = "Подтверждён нисходящий тренд"

    # Use last closed candle close as entry reference.
    # Live ticker is displayed separately.
    entry = close15[-1]

    risk = volatility * 1.5

    if direction == "BUY":

        sl = entry - risk
        tp1 = entry + risk
        tp2 = entry + risk * 2
        tp3 = entry + risk * 3

    elif direction == "SELL":

        sl = entry + risk
        tp1 = entry - risk
        tp2 = entry - risk * 2
        tp3 = entry - risk * 3

    else:

        sl = tp1 = tp2 = tp3 = None

    return {
        "direction": direction,
        "reason": reason,
        "price": price,
        "entry": entry,
        "sl": sl,
        "tp1": tp1,
        "tp2": tp2,
        "tp3": tp3,
        "rsi": current_rsi,
        "time": m15[-1]["time"]
    }


# ======================================
# MESSAGE
# ======================================

def format_signal(x):

    now = datetime.now(
        timezone.utc
    ).strftime("%H:%M UTC")

    header = (
        "🥇 GOLD AI PRO 16.0\n"
        "━━━━━━━━━━━━━━━━━━\n"
    )

    if x["direction"] == "WAIT":

        return (
            header +
            "🟡 WAIT — ОЖИДАНИЕ\n"
            f"Причина: {x['reason']}\n"
            f"Цена Bybit: {x['price']:.2f}\n"
            f"RSI: {x['rsi']:.1f}\n"
            f"Время: {now}\n"
            "Нет подтверждённого входа."
        )

    return (
        header +
        f"{'🟢' if x['direction']=='BUY' else '🔴'} "
        f"{x['direction']}\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"Источник: Bybit {SYMBOL}\n"
        f"Цена Bybit: {x['price']:.2f}\n"
        f"Entry: {x['entry']:.2f}\n"
        f"SL: {x['sl']:.2f}\n"
        f"TP1: {x['tp1']:.2f}\n"
        f"TP2: {x['tp2']:.2f}\n"
        f"TP3: {x['tp3']:.2f}\n"
        f"RSI: {x['rsi']:.1f}\n"
        f"Причина: {x['reason']}\n"
        f"Время: {now}\n"
        "⚠️ Цена может отличаться от MT5."
    )


# ======================================
# MAIN
# ======================================

def main():

    if "ВСТАВЬ" in TOKEN or "ВСТАВЬ" in CHAT_ID:
        raise SystemExit("Заполни токен и CHAT_ID")

    offset = 0
    last_candle = 0
    last_scan = 0

    send(
        "🥇 GOLD AI PRO 16.0\n"
        "Бот запущен.\n"
        "Источник: Bybit XAUUSDT\n"
        "Анализ: M15 + H1\n"
        "BUY / SELL / WAIT"
    )

    while True:

        try:

            for update in updates(offset):

                offset = update["update_id"] + 1

                msg = update.get("message", {})

                if str(msg.get("chat", {}).get("id")) != str(CHAT_ID):
                    continue

                command = msg.get("text", "").strip().upper()

                if command in ["/START", "📊 СИГНАЛ", "/SIGNAL"]:

                    send("⏳ Анализ рынка...")

                    try:
                        result = analyze()
                        send(format_signal(result))
                    except Exception as error:
                        send(
                            "🟡 WAIT\n"
                            "Нет надёжных данных.\n"
                            f"{str(error)[:250]}"
                        )

                elif command in ["/STATUS", "📈 СТАТУС"]:

                    send(
                        "🥇 GOLD AI PRO 16.0\n"
                        "Статус: работает\n"
                        f"Источник: Bybit {SYMBOL}\n"
                        "Таймфреймы: M15 + H1"
                    )

                elif command in ["/HELP", "ℹ️ ПОМОЩЬ"]:

                    send(
                        "/start — запуск\n"
                        "/signal — анализ\n"
                        "/status — статус"
                    )

            if time.time() - last_scan >= SCAN_SECONDS:

                try:

                    result = analyze()

                    if result["time"] != last_candle:

                        last_candle = result["time"]

                        if result["direction"] in ["BUY", "SELL"]:
                            send(format_signal(result))

                except Exception as error:

                    logging.error(str(error))

                last_scan = time.time()

        except Exception as error:

            logging.error(str(error))

        time.sleep(3)


if __name__ == "__main__":
    main()
