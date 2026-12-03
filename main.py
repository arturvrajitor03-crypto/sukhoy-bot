
import time
import threading
import requests
import pandas as pd
from flask import Flask, jsonify

# ==================================================
# 9241841874:AAEzhDrKaYVetMgcyRjq3ywK2YQS0RaRib4
# ==================================================

BOT_TOKEN = "9241841874:AAEzhDrKaYVetMgcyRjq3ywK2YQS0RaRib4"

# ==================================================
# НАСТРОЙКИ БОТА
# ==================================================

SYMBOL = "XAUTUSDT"
INTERVAL = "15"
BYBIT_URL = "https://api.bybit.com"

CHECK_SECONDS = 20
MIN_ADX = 25
MIN_SCORE = 6

TELEGRAM_URL = (
    f"https://api.telegram.org/bot{BOT_TOKEN}"
)

app = Flask(__name__)

chat_ids = set()
last_candle = None
last_signal = None
last_error = "Ошибок пока нет"


# ==================================================
# 2. ВЕБ-СЕРВЕР ДЛЯ RENDER
# ==================================================

@app.route("/")
def home():
    return jsonify({
        "status": "GOLD SNIPER PRO работает",
        "symbol": SYMBOL,
        "timeframe": "M15"
    })


@app.route("/health")
def health():
    return "OK", 200


def start_web():
    port = int(__import__("os").environ.get("PORT", 10000))
    app.run(host="0.0.0.0", port=port, use_reloader=False)


# ==================================================
# 3. TELEGRAM
# ==================================================

def send_message(chat_id, message):
    try:
        requests.post(
            TELEGRAM_URL + "/sendMessage",
            json={
                "chat_id": chat_id,
                "text": message
            },
            timeout=15
        )
    except Exception as e:
        print("Ошибка Telegram:", e)


def send_all(message):
    for chat_id in list(chat_ids):
        send_message(chat_id, message)


def get_updates(offset=None):
    try:
        response = requests.get(
            TELEGRAM_URL + "/getUpdates",
            params={
                "offset": offset,
                "timeout": 10
            },
            timeout=20
        )
        response.raise_for_status()
        data = response.json()

        if data.get("ok"):
            return data.get("result", [])

    except Exception as e:
        print("Ошибка получения сообщений:", e)

    return []


# ==================================================
# 4. ЗАГРУЗКА КОТИРОВОК BYBIT
# ==================================================

def get_candles():
    response = requests.get(
        BYBIT_URL + "/v5/market/kline",
        params={
            "category": "spot",
            "symbol": SYMBOL,
            "interval": INTERVAL,
            "limit": 250
        },
        timeout=15
    )

    response.raise_for_status()
    result = response.json()

    if result.get("retCode") != 0:
        raise Exception(result.get("retMsg", "Ошибка Bybit"))

    rows = result["result"]["list"]

    if len(rows) < 100:
        raise Exception("Недостаточно свечей для анализа")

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
        df[col] = pd.to_numeric(df[col])

    df["time"] = pd.to_numeric(df["time"])

    df = df.sort_values("time").reset_index(drop=True)

    # Последняя свеча ещё формируется — исключаем её
    df = df.iloc[:-1].copy()

    return df


# ==================================================
# 5. ИНДИКАТОРЫ
# ==================================================

def calculate_indicators(df):

    close = df["close"]
    high = df["high"]
    low = df["low"]
    volume = df["volume"]

    # EMA
    df["ema50"] = close.ewm(
        span=50, adjust=False
    ).mean()

    df["ema200"] = close.ewm(
        span=200, adjust=False
    ).mean()

    # RSI 14
    delta = close.diff()

    gain = delta.clip(lower=0)
    loss = -delta.clip(upper=0)

    avg_gain = gain.ewm(
        alpha=1/14, adjust=False
    ).mean()

    avg_loss = loss.ewm(
        alpha=1/14, adjust=False
    ).mean()

    rs = avg_gain / avg_loss.replace(0, 0.000001)

    df["rsi"] = 100 - (100 / (1 + rs))

    # MACD
    ema12 = close.ewm(
        span=12, adjust=False
    ).mean()

    ema26 = close.ewm(
        span=26, adjust=False
    ).mean()

    df["macd"] = ema12 - ema26

    df["macd_signal"] = df["macd"].ewm(
        span=9, adjust=False
    ).mean()

    df["macd_hist"] = (
        df["macd"] - df["macd_signal"]
    )

    # ATR
    previous_close = close.shift(1)

    tr = pd.concat([
        high - low,
        (high - previous_close).abs(),
        (low - previous_close).abs()
    ], axis=1).max(axis=1)

    df["atr"] = tr.ewm(
        alpha=1/14, adjust=False
    ).mean()

    # ADX
    up_move = high.diff()
    down_move = -low.diff()

    plus_dm = up_move.where(
        (up_move > down_move) & (up_move > 0), 0
    )

    minus_dm = down_move.where(
        (down_move > up_move) & (down_move > 0), 0
    )

    atr_safe = df["atr"].replace(0, 0.000001)

    plus_di = 100 * plus_dm.ewm(
        alpha=1/14, adjust=False
    ).mean() / atr_safe

    minus_di = 100 * minus_dm.ewm(
        alpha=1/14, adjust=False
    ).mean() / atr_safe

    dx = 100 * (
        (plus_di - minus_di).abs()
        / (plus_di + minus_di).replace(0, 0.000001)
    )

    df["adx"] = dx.ewm(
        alpha=1/14, adjust=False
    ).mean()

    df["plus_di"] = plus_di
    df["minus_di"] = minus_di

    # VWAP за последние 96 свечей
    typical = (high + low + close) / 3

    pv = typical * volume

    df["vwap"] = (
        pv.rolling(96).sum()
        / volume.rolling(96).sum().replace(0, 0.000001)
    )

    # Bollinger Bands
    middle = close.rolling(20).mean()
    std = close.rolling(20).std()

    df["bb_upper"] = middle + 2 * std
    df["bb_lower"] = middle - 2 * std

    # Средний объём
    df["volume_avg"] = volume.rolling(20).mean()

    return df


# ==================================================
# 6. GOLD SNIPER PRO — ПОИСК СИГНАЛА
# ==================================================

def analyze_market():

    global last_error

    df = get_candles()
    df = calculate_indicators(df)

    current = df.iloc[-1]
    previous = df.iloc[-2]

    price = float(current["close"])
    atr = float(current["atr"])
    adx = float(current["adx"])
    rsi = float(current["rsi"])

    if pd.isna(atr) or atr <= 0:
        raise Exception("Ошибка расчёта ATR")

    if pd.isna(adx) or pd.isna(rsi):
        raise Exception("Недостаточно данных индикаторов")

    buy_checks = [
        current["ema50"] > current["ema200"],
        price > current["ema50"],
        rsi > 52 and rsi < 72,
        current["macd_hist"] > 0,
        adx >= MIN_ADX and current["plus_di"] > current["minus_di"],
        price > current["vwap"]
    ]

    sell_checks = [
        current["ema50"] < current["ema200"],
        price < current["ema50"],
        rsi < 48 and rsi > 28,
        current["macd_hist"] < 0,
        adx >= MIN_ADX and current["minus_di"] > current["plus_di"],
        price < current["vwap"]
    ]

    buy_score = sum(bool(x) for x in buy_checks)
    sell_score = sum(bool(x) for x in sell_checks)

    if buy_score >= MIN_SCORE and buy_score > sell_score:
        direction = "BUY"
        score = buy_score

    elif sell_score >= MIN_SCORE and sell_score > buy_score:
        direction = "SELL"
        score = sell_score

    else:
        last_error = "Рынок пока не дал достаточно подтверждений"
        return None

    # Проверка свечного импульса
    candle_up = current["close"] > current["open"]
    candle_down = current["close"] < current["open"]

    if direction == "BUY" and not candle_up:
        return None

    if direction == "SELL" and not candle_down:
        return None

    # Расчёт риска и целей
    if direction == "BUY":
        stop = price - atr * 1.3
        tp1 = price + atr * 1.3
        tp2 = price + atr * 2.0
        tp3 = price + atr * 3.0

    else:
        stop = price + atr * 1.3
        tp1 = price - atr * 1.3
        tp2 = price - atr * 2.0
        tp3 = price - atr * 3.0

    timestamp = int(current["time"])

    message = (
        "🎯 GOLD SNIPER PRO\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"📊 Инструмент: {SYMBOL}\n"
        "⏱ Таймфрейм: M15\n\n"
        f"🚀 СИГНАЛ: {direction}\n"
        f"⭐ Подтверждения: {score}/6\n\n"
        f"💰 Вход: {price:.2f}\n"
        f"🛑 Stop Loss: {stop:.2f}\n\n"
        f"🎯 TP1: {tp1:.2f}\n"
        f"🎯 TP2: {tp2:.2f}\n"
        f"🎯 TP3: {tp3:.2f}\n\n"
        f"📈 RSI: {rsi:.1f}\n"
        f"💪 ADX: {adx:.1f}\n"
        f"📉 EMA 50: {current['ema50']:.2f}\n"
        f"📉 EMA 200: {current['ema200']:.2f}\n"
        "━━━━━━━━━━━━━━━━━━\n"
        "⚠️ Сигнал не гарантирует прибыль.\n"
        "Проверь цену у своего брокера."
    )

    return {
        "timestamp": timestamp,
        "message": message,
        "direction": direction
    }


# ==================================================
# 7. ПРОВЕРКА НОВОЙ СВЕЧИ
# ==================================================

def check_market():

    global last_candle, last_signal, last_error

    try:
        signal = analyze_market()

        df = get_candles()
        candle_time = int(df.iloc[-1]["time"])

        if candle_time == last_candle:
            return

        last_candle = candle_time

        if signal is not None:
            last_signal = signal
            send_all(signal["message"])
            print("НОВЫЙ СИГНАЛ:", signal["direction"])
        else:
            print("Новая свеча. Сигнала нет.")

        last_error = "Ошибок пока нет"

    except Exception as e:
        last_error = str(e)
        print("Ошибка анализа:", last_error)


# ==================================================
# 8. КОМАНДЫ TELEGRAM
# ==================================================

def handle_message(update):

    message = update.get("message", {})

    if not message:
        return

    chat_id = message["chat"]["id"]
    text = message.get("text", "").strip().lower()

    if text.startswith("/start"):

        chat_ids.add(chat_id)

        send_message(
            chat_id,
            "🎯 GOLD SNIPER PRO\n\n"
            "Бот запущен!\n"
            "Я анализирую золото на M15.\n\n"
            "/signal — проверить рынок\n"
            "/status — состояние бота\n"
            "/help — помощь\n\n"
            "Сигналы BUY и SELL будут приходить автоматически."
        )

    elif text.startswith("/help"):

        send_message(
            chat_id,
            "📖 КОМАНДЫ БОТА\n\n"
            "/start — подключить уведомления\n"
            "/signal — получить анализ\n"
            "/status — проверить работу бота"
        )

    elif text.startswith("/status"):

        send_message(
            chat_id,
            "🟢 GOLD SNIPER PRO\n\n"
            f"Инструмент: {SYMBOL}\n"
            "Таймфрейм: M15\n"
            "Режим: автоматический\n"
            f"Последняя информация: {last_error}"
        )

    elif text.startswith("/signal"):

        send_message(chat_id, "🔍 Анализирую рынок...")

        try:
            signal = analyze_market()

            if signal:
                send_message(chat_id, signal["message"])
            else:
                send_message(
                    chat_id,
                    "⏳ Сейчас нет достаточно сильного сигнала.\n"
                    "Ждём подтверждения."
                )

        except Exception as e:
            send_message(
                chat_id,
                "Ошибка анализа: " + str(e)
            )


# ==================================================
# 9. ЗАПУСК
# ==================================================

def main():

    global last_error

    if (
        not BOT_TOKEN
        or BOT_TOKEN == "ВСТАВЬ_СЮДА_ТОКЕН_ОТ_BOTFATHER"
    ):
        raise RuntimeError(
            "Вставь токен Telegram в начало файла main.py"
        )

    threading.Thread(
        target=start_web,
        daemon=True
    ).start()

    print("GOLD SNIPER PRO ЗАПУЩЕН")

    offset = None
    next_check = 0

    while True:

        try:
            updates = get_updates(offset)

            for update in updates:

                offset = update["update_id"] + 1
                handle_message(update)

            if time.time() >= next_check:
                check_market()
                next_check = time.time() + CHECK_SECONDS

        except Exception as e:
            last_error = str(e)
            print("Главная ошибка:", e)
            time.sleep(5)


if __name__ == "__main__":
    main()
