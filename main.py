```python
# bot.py
# Python 3.10+
# Установить зависимость: pip install requests
# Впишите токен Telegram-бота и chat_id. По умолчанию — спотовая пара XAUTUSDT.

import json
import time
from pathlib import Path

import requests

TELEGRAM_TOKEN = "9241841874:AAEzhDrKaYVetMgcyRjq3ywK2YQS0RaRib4"
CHAT_ID = "8131803573"

SYMBOL = "XAUTUSDT"
INTERVAL = "15"
CATEGORY = "spot"
CHECK_EVERY_SECONDS = 30
STATE_FILE = Path("bot_state.json")

BYBIT_URL = "https://api.bybit.com/v5/market/kline"
TELEGRAM_URL = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
session = requests.Session()


def ema(values, period):
    alpha = 2 / (period + 1)
    result = [values[0]]
    for value in values[1:]:
        result.append(alpha * value + (1 - alpha) * result[-1])
    return result


def rsi(values, period=14):
    result = [None] * len(values)
    if len(values) <= period:
        return result

    gains = [max(values[i] - values[i - 1], 0) for i in range(1, len(values))]
    losses = [max(values[i - 1] - values[i], 0) for i in range(1, len(values))]

    avg_gain = sum(gains[:period]) / period
    avg_loss = sum(losses[:period]) / period

    def value(gain, loss):
        if loss == 0:
            return 100.0
        return 100 - (100 / (1 + gain / loss))

    result[period] = value(avg_gain, avg_loss)

    for i in range(period + 1, len(values)):
        avg_gain = (avg_gain * (period - 1) + gains[i - 1]) / period
        avg_loss = (avg_loss * (period - 1) + losses[i - 1]) / period
        result[i] = value(avg_gain, avg_loss)

    return result


def atr(candles, period=14):
    true_ranges = []
    for i, candle in enumerate(candles):
        high, low, close = candle["high"], candle["low"], candle["close"]
        previous_close = candles[i - 1]["close"] if i else close
        true_ranges.append(max(
            high - low,
            abs(high - previous_close),
            abs(low - previous_close),
        ))

    if len(true_ranges) < period:
        return None
    return sum(true_ranges[-period:]) / period


def get_closed_candles():
    response = session.get(
        BYBIT_URL,
        params={
            "category": CATEGORY,
            "symbol": SYMBOL,
            "interval": INTERVAL,
            "limit": 200,
        },
        timeout=15,
    )
    response.raise_for_status()
    data = response.json()

    if data.get("retCode") != 0:
        raise RuntimeError(f"Bybit API: {data.get('retMsg')}")

    now_ms = int(time.time() * 1000)
    interval_ms = 15 * 60 * 1000
    rows = sorted(data["result"]["list"], key=lambda row: int(row[0]))

    candles = []
    for row in rows:
        start = int(row[0])
        if start + interval_ms <= now_ms:
            candles.append({
                "time": start,
                "high": float(row[2]),
                "low": float(row[3]),
                "close": float(row[4]),
            })
    return candles


def send_telegram(text):
    response = session.post(
        TELEGRAM_URL,
        data={"chat_id": CHAT_ID, "text": text},
        timeout=15,
    )
    response.raise_for_status()
    result = response.json()
    if not result.get("ok"):
        raise RuntimeError(f"Telegram API: {result}")


def load_last_candle():
    if STATE_FILE.exists():
        try:
            return json.loads(STATE_FILE.read_text()).get("last_candle")
        except (json.JSONDecodeError, OSError):
            pass
    return None


def save_last_candle(candle_time):
    STATE_FILE.write_text(json.dumps({"last_candle": candle_time}))


def check_signal():
    candles = get_closed_candles()
    if len(candles) < 60:
        return

    latest = candles[-1]
    if latest["time"] == load_last_candle():
        return

    closes = [candle["close"] for candle in candles]
    ema20 = ema(closes, 20)
    ema50 = ema(closes, 50)
    rsi_values = rsi(closes, 14)
    volatility = atr(candles, 14)

    if volatility is None or rsi_values[-1] is None:
        save_last_candle(latest["time"])
        return

    direction = None
    if ema20[-2] <= ema50[-2] and ema20[-1] > ema50[-1] and 50 <= rsi_values[-1] <= 70:
        direction = "BUY"
    elif ema20[-2] >= ema50[-2] and ema20[-1] < ema50[-1] and 30 <= rsi_values[-1] <= 50:
        direction = "SELL"

    save_last_candle(latest["time"])

    if direction is None:
        return

    entry = latest["close"]
    risk = volatility * 1.5

    if direction == "BUY":
        stop = entry - risk
        targets = [entry + risk, entry + 2 * risk, entry + 3 * risk]
    else:
        stop = entry + risk
        targets = [entry - risk, entry - 2 * risk, entry - 3 * risk]

    message = (
        f"{direction} — {SYMBOL}, 15m\n"
        f"Вход: {entry:.4f}\n"
        f"Стоп-лосс: {stop:.4f}\n"
        f"TP1: {targets[0]:.4f}\n"
        f"TP2: {targets[1]:.4f}\n"
        f"TP3: {targets[2]:.4f}\n"
        f"RSI: {rsi_values[-1]:.1f}"
    )
    send_telegram(message)
    print(message)


def main():
    if "ВСТАВЬТЕ_" in TELEGRAM_TOKEN or "ВСТАВЬТЕ_" in CHAT_ID:
        raise SystemExit("Заполните TELEGRAM_TOKEN и CHAT_ID в начале файла.")

    print(f"Бот запущен: Bybit {SYMBOL}, таймфрейм 15 минут.")
    while True:
        try:
            check_signal()
        except Exception as error:
            print(f"Ошибка: {error}")
        time.sleep(CHECK_EVERY_SECONDS)


if __name__ == "__main__":
    main()
```

Впишите токен и `chat_id`, затем запустите: `python bot.py`. Если Bybit не найдёт `XAUTUSDT`, укажите в `SYMBOL` доступный у вас символ золота. Бот отправляет сигналы, но не открывает сделки.

*Я не лицензированный финансовый специалист; ответ создан ИИ и может содержать ошибки.*
