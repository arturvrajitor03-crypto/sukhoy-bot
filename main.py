
# ============================================================
# GOLD AI PRO 15.0 ELITE
# Telegram Gold Signal Bot
# Python 3.10+
# Install: pip install requests
#
# Data: Bybit XAUUSDT linear futures
# Timeframes: M15 + H1
# Signals: BUY / SELL / WAIT
# Entry / SL / TP1 / TP2 / TP3
# Telegram polling + automatic signal monitoring
# ============================================================

import os
import time
import json
import logging
import requests

from datetime import datetime, timezone
from pathlib import Path

# ================= CONFIG =================

TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN", "ВСТАВЬ_ТОКЕН")
CHAT_ID = os.getenv("CHAT_ID", "ВСТАВЬ_CHAT_ID")

SYMBOL = "XAUUSDT"
CATEGORY = "linear"

TIMEFRAME = "15"
HTF = "60"

CHECK_SECONDS = 60
ATR_PERIOD = 14

RISK_ATR = 1.5
MIN_RR = 1.0

STATE_FILE = Path("gold_state.json")

BYBIT_URL = "https://api.bybit.com/v5/market/kline"
TICKER_URL = "https://api.bybit.com/v5/market/tickers"

TG_URL = (
    f"https://api.telegram.org/bot{TELEGRAM_TOKEN}"
)

session = requests.Session()

session.headers.update({
    "User-Agent": "GOLD-AI-PRO-15"
})

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s"
)

# ================= STATE =================

def load_state():
    try:
        if STATE_FILE.exists():
            return json.loads(
                STATE_FILE.read_text()
            )
    except Exception:
        pass

    return {
        "last_candle": 0,
        "last_update": 0,
        "offset": 0
    }


state = load_state()


def save_state():
    STATE_FILE.write_text(
        json.dumps(state, indent=2)
    )


# ================= TELEGRAM =================

def tg_send(text, keyboard=None):

    payload = {
        "chat_id": CHAT_ID,
        "text": text
    }

    if keyboard:
        payload["reply_markup"] = json.dumps(
            keyboard
        )

    response = session.post(
        TG_URL + "/sendMessage",
        data=payload,
        timeout=20
    )

    response.raise_for_status()

    result = response.json()

    if not result.get("ok"):
        raise RuntimeError(
            f"Telegram error: {result}"
        )


def get_updates():

    response = session.get(
        TG_URL + "/getUpdates",
        params={
            "offset": state["offset"],
            "timeout": 5
        },
        timeout=15
    )

    response.raise_for_status()

    data = response.json()

    if not data.get("ok"):
        return []

    return data.get("result", [])


def keyboard():

    return {
        "keyboard": [
            [{"text": "📊 СИГНАЛ"}],
            [{"text": "📈 СТАТУС"}],
            [{"text": "ℹ️ ПОМОЩЬ"}]
        ],
        "resize_keyboard": True
    }


# ================= MARKET DATA =================

def get_candles(interval, limit=200):

    response = session.get(
        BYBIT_URL,
        params={
            "category": CATEGORY,
            "symbol": SYMBOL,
            "interval": interval,
            "limit": limit
        },
        timeout=20
    )

    response.raise_for_status()

    data = response.json()

    if data.get("retCode") != 0:
        raise RuntimeError(
            data.get("retMsg", "Bybit API error")
        )

    rows = data["result"]["list"]

    rows.sort(
        key=lambda row: int(row[0])
    )

    now = int(time.time() * 1000)

    interval_ms = int(interval) * 60 * 1000

    candles = []

    for row in rows:

        start = int(row[0])

        # Ignore candle which is still forming
        if start + interval_ms > now:
            continue

        candles.append({
            "time": start,
            "open": float(row[1]),
            "high": float(row[2]),
            "low": float(row[3]),
            "close": float(row[4]),
            "volume": float(row[5])
        })

    return candles


def get_price():

    response = session.get(
        TICKER_URL,
        params={
            "category": CATEGORY,
            "symbol": SYMBOL
        },
        timeout=15
    )

    response.raise_for_status()

    data = response.json()

    if data.get("retCode") != 0:
        raise RuntimeError(
            data.get("retMsg")
        )

    result = data["result"]["list"]

    if not result:
        raise RuntimeError(
            "Ticker is empty"
        )

    return float(result[0]["lastPrice"])


# ================= INDICATORS =================

def ema(values, period):

    alpha = 2 / (period + 1)

    result = [values[0]]

    for value in values[1:]:

        result.append(
            alpha * value
            + (1 - alpha) * result[-1]
        )

    return result


def rsi(values, period=14):

    if len(values) <= period:
        return [None] * len(values)

    result = [None] * len(values)

    gains = []
    losses = []

    for i in range(1, len(values)):

        change = values[i] - values[i - 1]

        gains.append(max(change, 0))
        losses.append(max(-change, 0))

    avg_gain = sum(gains[:period]) / period
    avg_loss = sum(losses[:period]) / period

    def calc(gain, loss):

        if loss == 0:
            return 100.0

        rs = gain / loss

        return 100 - 100 / (1 + rs)

    result[period] = calc(
        avg_gain,
        avg_loss
    )

    for i in range(period + 1, len(values)):

        avg_gain = (
            avg_gain * (period - 1)
            + gains[i - 1]
        ) / period

        avg_loss = (
            avg_loss * (period - 1)
            + losses[i - 1]
        ) / period

        result[i] = calc(
            avg_gain,
            avg_loss
        )

    return result


def atr(candles, period=14):

    ranges = []

    for i, candle in enumerate(candles):

        high = candle["high"]
        low = candle["low"]

        if i == 0:
            prev_close = candle["close"]
        else:
            prev_close = candles[i - 1]["close"]

        tr = max(
            high - low,
            abs(high - prev_close),
            abs(low - prev_close)
        )

        ranges.append(tr)

    if len(ranges) < period:
        return None

    return sum(ranges[-period:]) / period


# ================= ANALYSIS =================

def analyze():

    m15 = get_candles(TIMEFRAME)
    h1 = get_candles(HTF)

    if len(m15) < 100 or len(h1) < 100:

        return {
            "direction": "WAIT",
            "reason": "Недостаточно свечей"
        }

    closes = [
        candle["close"]
        for candle in m15
    ]

    h1_closes = [
        candle["close"]
        for candle in h1
    ]

    ema20 = ema(closes, 20)
    ema50 = ema(closes, 50)

    h1_ema20 = ema(h1_closes, 20)
    h1_ema50 = ema(h1_closes, 50)

    rsi_values = rsi(closes, 14)

    volatility = atr(
        m15,
        ATR_PERIOD
    )

    if volatility is None:
        return {
            "direction": "WAIT",
            "reason": "ATR недоступен"
        }

    candle = m15[-1]

    close = candle["close"]

    rsi_now = rsi_values[-1]

    if rsi_now is None:
        return {
            "direction": "WAIT",
            "reason": "RSI недоступен"
        }

    # H1 trend filter
    h1_buy = (
        h1_ema20[-1] > h1_ema50[-1]
        and h1_closes[-1] > h1_ema20[-1]
    )

    h1_sell = (
        h1_ema20[-1] < h1_ema50[-1]
        and h1_closes[-1] < h1_ema20[-1]
    )

    # M15 trend
    m15_buy = (
        ema20[-1] > ema50[-1]
        and close > ema20[-1]
    )

    m15_sell = (
        ema20[-1] < ema50[-1]
        and close < ema20[-1]
    )

    # Breakout of previous 3 closed candles
    prev_high = max(
        x["high"] for x in m15[-4:-1]
    )

    prev_low = min(
        x["low"] for x in m15[-4:-1]
    )

    breakout_buy = close > prev_high

    breakout_sell = close < prev_low

    # RSI protection
    rsi_buy = 52 <= rsi_now <= 68

    rsi_sell = 32 <= rsi_now <= 48

    direction = "WAIT"

    reason = "Нет подтверждённого входа"

    # BUY
    if (
        h1_buy
        and m15_buy
        and rsi_buy
        and breakout_buy
    ):

        direction = "BUY"

        reason = (
            "Тренд H1/M15 вверх, "
            "RSI подтверждает импульс"
        )

    # SELL
    elif (
        h1_sell
        and m15_sell
        and rsi_sell
        and breakout_sell
    ):

        direction = "SELL"

        reason = (
            "Тренд H1/M15 вниз, "
            "RSI подтверждает импульс"
        )

    # Risk calculation
    entry = close

    risk = volatility * RISK_ATR

    if direction == "BUY":

        stop = entry - risk

        tp1 = entry + risk * 1
        tp2 = entry + risk * 2
        tp3 = entry + risk * 3

    elif direction == "SELL":

        stop = entry + risk

        tp1 = entry - risk * 1
        tp2 = entry - risk * 2
        tp3 = entry - risk * 3

    else:

        stop = None
        tp1 = None
        tp2 = None
        tp3 = None

    return {
        "direction": direction,
        "reason": reason,
        "entry": entry,
        "stop": stop,
        "tp1": tp1,
        "tp2": tp2,
        "tp3": tp3,
        "rsi": rsi_now,
        "atr": volatility,
        "candle_time": candle["time"],
        "price": get_price()
    }


# ================= SIGNAL MESSAGE =================

def make_message(result):

    direction = result["direction"]

    now = datetime.now(
        timezone.utc
    ).strftime("%H:%M:%S UTC")

    if direction == "WAIT":

        return (
            "🥇 GOLD AI PRO 15.0\n"
            "━━━━━━━━━━━━━━━━\n"
            "🟡 WAIT — ОЖИДАНИЕ\n"
            "━━━━━━━━━━━━━━━━\n"
            f"Причина: {result['reason']}\n"
            f"Время: {now}\n"
            "Нет подтверждённого входа.\n"
            "Не открывать сделку."
        )

    emoji = (
        "🟢" if direction == "BUY"
        else "🔴"
    )

    return (
        "🥇 GOLD AI PRO 15.0 ELITE\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"{emoji} {direction}\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"Инструмент: {SYMBOL}\n"
        "Таймфрейм: M15 + H1\n"
        f"Цена Bybit: {result['price']:.2f}\n"
        f"Entry: {result['entry']:.2f}\n"
        f"SL: {result['stop']:.2f}\n"
        f"TP1: {result['tp1']:.2f}\n"
        f"TP2: {result['tp2']:.2f}\n"
        f"TP3: {result['tp3']:.2f}\n"
        f"RSI: {result['rsi']:.1f}\n"
        f"ATR: {result['atr']:.2f}\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"Причина: {result['reason']}\n"
        f"Время: {now}\n"
        "⚠️ Сигнал не гарантирует прибыль."
    )


# ================= TELEGRAM COMMANDS =================

def handle_updates():

    updates = get_updates()

    for update in updates:

        state["offset"] = (
            update["update_id"] + 1
        )

        message = update.get("message")

        if not message:
            continue

        chat = str(
            message["chat"]["id"]
        )

        if chat != str(CHAT_ID):
            continue

        text = message.get(
            "text", ""
        ).strip().upper()

        if text == "/START":

            tg_send(
                "🥇 GOLD AI PRO 15.0 ELITE\n"
                "Бот запущен.\n"
                "Анализ Bybit XAUUSDT.\n"
                "M15 + H1\n"
                "BUY / SELL / WAIT\n\n"
                "Нажми СИГНАЛ для анализа.",
                keyboard()
            )

        elif text in [
            "📊 СИГНАЛ",
            "/SIGNAL"
        ]:

            try:

                result = analyze()

                tg_send(
                    make_message(result),
                    keyboard()
                )

            except Exception as error:

                tg_send(
                    "⚠️ WAIT\n"
                    "Ошибка получения данных.\n"
                    f"{str(error)[:300]}\n"
                    "Новый вход не подтверждён.",
                    keyboard()
                )

        elif text in [
            "📈 СТАТУС",
            "/STATUS"
        ]:

            tg_send(
                "🥇 GOLD AI PRO 15.0\n"
                "Статус: работает\n"
                f"Инструмент: {SYMBOL}\n"
                "Источник: Bybit Futures\n"
                "Таймфрейм: M15 + H1\n"
                f"Проверка: {CHECK_SECONDS} сек\n"
                "Автосигналы: включены",
                keyboard()
            )

        elif text in [
            "ℹ️ ПОМОЩЬ",
            "/HELP"
        ]:

            tg_send(
                "Команды:\n"
                "/start — запуск\n"
                "/signal — анализ\n"
                "/status — статус\n\n"
                "BUY — покупка\n"
                "SELL — продажа\n"
                "WAIT — нет входа\n\n"
                "Бот не открывает сделки.",
                keyboard()
            )

        save_state()


# ================= AUTO MONITOR =================

def auto_check():

    candles = get_candles(
        TIMEFRAME
    )

    if len(candles) < 100:
        return

    latest = candles[-1]

    if latest["time"] == state["last_candle"]:
        return

    result = analyze()

    # Save candle after successful analysis
    state["last_candle"] = latest["time"]

    save_state()

    if result["direction"] in [
        "BUY",
        "SELL"
    ]:

        tg_send(
            make_message(result),
            keyboard()
        )

        logging.info(
            "SIGNAL: %s",
            result["direction"]
        )

    else:

        logging.info(
            "WAIT: %s",
            result["reason"]
        )


# ================= MAIN =================

def main():

    if (
        "ВСТАВЬ" in TELEGRAM_TOKEN
        or "ВСТАВЬ" in CHAT_ID
    ):

        raise SystemExit(
            "Заполни TELEGRAM_TOKEN и CHAT_ID"
        )

    logging.info(
        "GOLD AI PRO 15.0 STARTED"
    )

    tg_send(
        "🥇 GOLD AI PRO 15.0 ELITE\n"
        "Бот запущен.\n"
        "Мониторинг Bybit XAUUSDT.\n"
        "M15 + H1\n"
        "BUY / SELL / WAIT",
        keyboard()
    )

    while True:

        try:

            handle_updates()

            now = time.time()

            if (
                now - state["last_update"]
                >= CHECK_SECONDS
            ):

                auto_check()

                state["last_update"] = now

                save_state()

        except Exception as error:

            logging.error(
                "ERROR: %s",
                error
            )

        time.sleep(5)


if __name__ == "__main__":

    main()
