
import os
import time
import asyncio
import logging
import threading
from datetime import datetime, timezone, timedelta

import requests
import pandas as pd
from flask import Flask, jsonify
from telegram import Update
from telegram.ext import (
    Application,
    CommandHandler,
    ContextTypes,
)

# ==========================================================
# 🔴 9241841874:AAEzhDrKaYVetMgcyRjq3ywK2YQS0RaRib4
# ==========================================================
BOT_TOKEN = "ВСТАВЬ_СЮДА_ТОКЕН_БОТА"9241841874:AAEzhDrKaYVetMgcyRjq3ywK2YQS0RaRib4"


# ==========================================================
# 🔵 4319b6cc183c4ce888097d28e3b50f90
# ==========================================================
API_KEY = "4319b6cc183c4ce888097d28e3b50f90"


# ==========================================================
# 🟢 8131803573
# 
# ==========================================================
ADMIN_ID = "8131803573"


# ==========================================================
# 🟣 4. ДОПОЛНИТЕЛЬНЫЕ КАНАЛЫ
# Сейчас оставить пустым.
# Позже сюда можно добавить ID двух каналов.
# Например: ["-1001234567890", "-1009876543210"]
# ==========================================================
CHANNEL_IDS = []


# ==========================================================
# ОСНОВНЫЕ НАСТРОЙКИ
# ==========================================================
SYMBOL = "XAU/USD"

TIMEFRAMES = {
    "5min": "M5",
    "15min": "M15",
    "1h": "H1",
}

SCAN_SECONDS = 60
SIGNAL_COOLDOWN = 1200
ATR_MULTIPLIER = 1.5

logging.basicConfig(
    format="%(asctime)s %(levelname)s %(message)s",
    level=logging.INFO,
)

logger = logging.getLogger(__name__)

app = Flask(__name__)

cache = {}
active_trade = None
last_signal_time = 0
last_m5_bar = None

confirmed_trend = None
candidate_trend = None
candidate_count = 0


# ==========================================================
# ПРОВЕРКА НАСТРОЕК
# ==========================================================
def check_settings():
    if not BOT_TOKEN or "ВСТАВЬ_" in BOT_TOKEN:
        raise RuntimeError("Не вставлен токен Telegram")

    if not API_KEY or "ВСТАВЬ_" in API_KEY:
        raise RuntimeError("Не вставлен ключ Twelve Data")

    if not ADMIN_ID or "ВСТАВЬ_" in ADMIN_ID:
        raise RuntimeError("Не вставлен Telegram ID")

    try:
        int(ADMIN_ID)
    except ValueError:
        raise RuntimeError("Telegram ID должен быть числом")


# ==========================================================
# КТО ПОЛЬЗУЕТСЯ БОТОМ
# ==========================================================
def is_admin(update):
    if not update.effective_user:
        return False

    return str(update.effective_user.id) == str(ADMIN_ID)


async def admin_only(update):
    if not is_admin(update):
        if update.effective_message:
            await update.effective_message.reply_text(
                "⛔ Этот бот доступен только владельцу."
            )
        return False

    return True


# ==========================================================
# КУДА ОТПРАВЛЯТЬ СИГНАЛЫ
# ==========================================================
def get_destinations():
    destinations = [str(ADMIN_ID)]

    for channel_id in CHANNEL_IDS:
        channel_id = str(channel_id)

        if channel_id and channel_id not in destinations:
            destinations.append(channel_id)

    return destinations


# ==========================================================
# ПОЛУЧЕНИЕ СВЕЧЕЙ TWELVE DATA
# ==========================================================
def get_candles(interval):
    cache_key = (SYMBOL, interval)
    now = time.time()

    if cache_key in cache:
        saved = cache[cache_key]

        if now - saved["time"] < 55:
            return saved["data"].copy()

    url = "https://api.twelvedata.com/time_series"

    params = {
        "symbol": SYMBOL,
        "interval": interval,
        "outputsize": 250,
        "apikey": API_KEY,
        "timezone": "UTC",
    }

    response = requests.get(
        url,
        params=params,
        timeout=20,
    )

    response.raise_for_status()
    result = response.json()

    if "values" not in result:
        message = result.get("message", str(result))
        raise RuntimeError("Twelve Data: " + message)

    df = pd.DataFrame(result["values"])

    for column in ["open", "high", "low", "close"]:
        df[column] = pd.to_numeric(
            df[column],
            errors="coerce",
        )

    df["datetime"] = pd.to_datetime(
        df["datetime"],
        utc=True,
        errors="coerce",
    )

    df = (
        df.dropna()
        .sort_values("datetime")
        .reset_index(drop=True)
    )

    if len(df) < 205:
        raise RuntimeError(
            "Недостаточно свечей. Получено: " + str(len(df))
        )

    cache[cache_key] = {
        "time": now,
        "data": df,
    }

    return df.copy()


# ==========================================================
# ОСТАВЛЯЕМ ТОЛЬКО ЗАКРЫТЫЕ СВЕЧИ
# ==========================================================
def closed_candles(df, interval):
    minutes = {
        "5min": 5,
        "15min": 15,
        "1h": 60,
    }[interval]

    now = datetime.now(timezone.utc) - timedelta(seconds=5)

    result = df[
        df["datetime"] + timedelta(minutes=minutes) <= now
    ].copy()

    if len(result) < 205:
        raise RuntimeError(
            "Недостаточно закрытых свечей"
        )

    return result.reset_index(drop=True)


# ==========================================================
# ИНДИКАТОРЫ
# ==========================================================
def add_indicators(df):
    df = df.copy()

    # EMA
    df["ema20"] = df["close"].ewm(span=20).mean()
    df["ema50"] = df["close"].ewm(span=50).mean()
    df["ema200"] = df["close"].ewm(span=200).mean()

    # RSI
    delta = df["close"].diff()

    gain = delta.clip(lower=0)
    loss = -delta.clip(upper=0)

    avg_gain = gain.ewm(
        alpha=1 / 14,
        adjust=False,
    ).mean()

    avg_loss = loss.ewm(
        alpha=1 / 14,
        adjust=False,
    ).mean()

    rs = avg_gain / avg_loss.replace(0, 0.000001)

    df["rsi"] = 100 - (100 / (1 + rs))

    # MACD
    ema12 = df["close"].ewm(span=12).mean()
    ema26 = df["close"].ewm(span=26).mean()

    df["macd"] = ema12 - ema26

    df["macd_signal"] = (
        df["macd"].ewm(span=9).mean()
    )

    # ATR
    high_low = df["high"] - df["low"]

    high_close = (
        df["high"] - df["close"].shift()
    ).abs()

    low_close = (
        df["low"] - df["close"].shift()
    ).abs()

    tr = pd.concat(
        [high_low, high_close, low_close],
        axis=1,
    ).max(axis=1)

    df["atr"] = tr.ewm(
        span=14,
        adjust=False,
    ).mean()

    # ADX и DI
    up = df["high"].diff()
    down = -df["low"].diff()

    plus_dm = up.where(
        (up > down) & (up > 0),
        0,
    )

    minus_dm = down.where(
        (down > up) & (down > 0),
        0,
    )

    atr_safe = df["atr"].replace(0, 0.000001)

    plus_di = (
        100 * plus_dm.ewm(span=14).mean()
        / atr_safe
    )

    minus_di = (
        100 * minus_dm.ewm(span=14).mean()
        / atr_safe
    )

    dx = (
        100 * (plus_di - minus_di).abs()
        / (plus_di + minus_di).replace(0, 0.000001)
    )

    df["adx"] = dx.ewm(span=14).mean()
    df["plus_di"] = plus_di
    df["minus_di"] = minus_di

    # Bollinger Bands
    df["bb_mid"] = df["close"].rolling(20).mean()

    bb_std = df["close"].rolling(20).std()

    df["bb_upper"] = df["bb_mid"] + 2 * bb_std
    df["bb_lower"] = df["bb_mid"] - 2 * bb_std

    # Stochastic
    low14 = df["low"].rolling(14).min()
    high14 = df["high"].rolling(14).max()

    df["stoch"] = (
        100 * (df["close"] - low14)
        / (high14 - low14).replace(0, 0.000001)
    )

    return df.dropna().reset_index(drop=True)


# ==========================================================
# АНАЛИЗ ОДНОГО ТАЙМФРЕЙМА
# ==========================================================
def analyze(df):
    row = df.iloc[-1]

    score = 0

    # EMA
    if row["ema20"] > row["ema50"] > row["ema200"]:
        score += 2

    elif row["ema20"] < row["ema50"] < row["ema200"]:
        score -= 2

    # Цена относительно EMA20
    if row["close"] > row["ema20"]:
        score += 1
    else:
        score -= 1

    # RSI
    if row["rsi"] > 55:
        score += 1

    elif row["rsi"] < 45:
        score -= 1

    # MACD
    if row["macd"] > row["macd_signal"]:
        score += 1
    else:
        score -= 1

    # ADX и DI
    if row["adx"] > 20:
        if row["plus_di"] > row["minus_di"]:
            score += 1
        else:
            score -= 1

    # Stochastic
    if row["stoch"] > 55:
        score += 1

    elif row["stoch"] < 45:
        score -= 1

    # Bollinger Bands
    if row["close"] > row["bb_upper"]:
        score -= 1

    elif row["close"] < row["bb_lower"]:
        score += 1

    return {
        "score": score,
        "price": float(row["close"]),
        "high": float(row["high"]),
        "low": float(row["low"]),
        "atr": float(row["atr"]),
        "rsi": float(row["rsi"]),
        "adx": float(row["adx"]),
        "time": row["datetime"],
    }


# ==========================================================
# АНАЛИЗ M5, M15, H1
# ==========================================================
def get_market():
    market = {}

    for interval, name in TIMEFRAMES.items():
        candles = get_candles(interval)

        candles = closed_candles(
            candles,
            interval,
        )

        indicators = add_indicators(candles)

        market[name] = analyze(indicators)

    return market


# ==========================================================
# ОПРЕДЕЛЕНИЕ ТРЕНДА
# ==========================================================
def trend_name(market):
    m15 = market["M15"]["score"]
    h1 = market["H1"]["score"]

    if m15 >= 2 and h1 >= 2:
        return "ВВЕРХ 🟢"

    if m15 <= -2 and h1 <= -2:
        return "ВНИЗ 🔴"

    return "БОКОВОЕ ДВИЖЕНИЕ 🟡"


# ==========================================================
# СОЗДАНИЕ СИГНАЛА
# ==========================================================
def make_signal(market):
    m5 = market["M5"]
    m15 = market["M15"]
    h1 = market["H1"]

    if (
        m5["score"] >= 5
        and m15["score"] >= 2
        and h1["score"] >= 2
    ):
        direction = "BUY"

    elif (
        m5["score"] <= -5
        and m15["score"] <= -2
        and h1["score"] <= -2
    ):
        direction = "SELL"

    else:
        return None

    entry = m5["price"]

    distance = max(
        m5["atr"] * ATR_MULTIPLIER,
        entry * 0.0005,
    )

    if direction == "BUY":
        sl = entry - distance
        tp1 = entry + distance
        tp2 = entry + distance * 2
        tp3 = entry + distance * 3

    else:
        sl = entry + distance
        tp1 = entry - distance
        tp2 = entry - distance * 2
        tp3 = entry - distance * 3

    return {
        "direction": direction,
        "entry": entry,
        "sl": sl,
        "tp1": tp1,
        "tp2": tp2,
        "tp3": tp3,
        "done": [False, False, False],
        "closed": False,
        "messages": {},
        "last_checked_bar": None,
    }


# ==========================================================
# ТЕКСТ СИГНАЛА
# ==========================================================
def signal_text(signal):
    return (
        "🎯 GOLD SNIPER ULTRA MAX\n"
        "━━━━━━━━━━━━━━━━━━\n\n"
        f"📍 НАПРАВЛЕНИЕ: {signal['direction']}\n\n"
        f"💰 ВХОД: {signal['entry']:.2f}\n"
        f"🛑 STOP LOSS: {signal['sl']:.2f}\n\n"
        f"🎯 TP1: {signal['tp1']:.2f}\n"
        f"🎯 TP2: {signal['tp2']:.2f}\n"
        f"🎯 TP3: {signal['tp3']:.2f}\n\n"
        "━━━━━━━━━━━━━━━━━━\n"
        "📊 Анализ: M5 + M15 + H1\n"
        "⚠️ Проверь цену у своего брокера."
    )


# ==========================================================
# ОТПРАВКА СИГНАЛА ТЕБЕ И В БУДУЩЕМ В КАНАЛЫ
# ==========================================================
async def publish_signal(application, signal):
    global active_trade

    active_trade = signal

    for destination in get_destinations():
        try:
            message = await application.bot.send_message(
                chat_id=destination,
                text=signal_text(signal),
            )

            active_trade["messages"][destination] = (
                message.message_id
            )

        except Exception as error:
            logger.error(
                "Не удалось отправить сообщение в %s: %s",
                destination,
                error,
            )

    if not active_trade["messages"]:
        active_trade = None
        raise RuntimeError(
            "Не удалось отправить сигнал ни в один чат"
        )


# ==========================================================
# ОБНОВЛЕНИЕ СООБЩЕНИЯ С TP И SL
# ==========================================================
def trade_update_text(trade):
    return (
        "🎯 GOLD SNIPER ULTRA MAX\n"
        "━━━━━━━━━━━━━━━━━━\n\n"
        f"📍 Направление: {trade['direction']}\n"
        f"💰 Вход: {trade['entry']:.2f}\n"
        f"🛑 SL: {trade['sl']:.2f}\n\n"
        f"{'✅' if trade['done'][0] else '⬜'} "
        f"TP1: {trade['tp1']:.2f}\n"
        f"{'✅' if trade['done'][1] else '⬜'} "
        f"TP2: {trade['tp2']:.2f}\n"
        f"{'✅' if trade['done'][2] else '⬜'} "
        f"TP3: {trade['tp3']:.2f}\n\n"
        "━━━━━━━━━━━━━━━━━━\n"
        "Статус отслеживания обновлён."
    )


async def edit_trade_messages(application, text):
    if not active_trade:
        return

    for chat_id, message_id in list(
        active_trade["messages"].items()
    ):
        try:
            await application.bot.edit_message_text(
                chat_id=chat_id,
                message_id=message_id,
                text=text,
            )

        except Exception as error:
            logger.warning(
                "Не удалось изменить сообщение: %s",
                error,
            )


# ==========================================================
# ПРОВЕРКА TP И SL ПО НОВОЙ ЗАКРЫТОЙ СВЕЧЕ
# ==========================================================
async def check_trade(application, market):
    global active_trade

    trade = active_trade

    if not trade or trade["closed"]:
        return

    candle = market["M5"]

    if candle["time"] == trade["last_checked_bar"]:
        return

    trade["last_checked_bar"] = candle["time"]

    high = candle["high"]
    low = candle["low"]

    if trade["direction"] == "BUY":
        sl_hit = low <= trade["sl"]

        targets = [
            high >= trade["tp1"],
            high >= trade["tp2"],
            high >= trade["tp3"],
        ]

    else:
        sl_hit = high >= trade["sl"]

        targets = [
            low <= trade["tp1"],
            low <= trade["tp2"],
            low <= trade["tp3"],
        ]

    # Консервативное правило:
    # если одна свеча коснулась SL и TP,
    # считаем, что сначала был SL.
    if sl_hit:
        trade["closed"] = True

        await edit_trade_messages(
            application,
            "❌ GOLD SNIPER\n\n"
            "STOP LOSS достигнут.\n"
            "Сигнал закрыт.",
        )

        logger.info("Сработал STOP LOSS")
        return

    changed = False

    for i in range(3):
        if targets[i] and not trade["done"][i]:
            trade["done"][i] = True
            changed = True

    if changed:
        text = trade_update_text(trade)

        if all(trade["done"]):
            trade["closed"] = True
            text += "\n\n🏆 ВСЕ ТРИ ЦЕЛИ ДОСТИГНУТЫ!"

        await edit_trade_messages(
            application,
            text,
        )


# ==========================================================
# TELEGRAM: /START
# ==========================================================
async def start_command(update, context):
    if not await admin_only(update):
        return

    await update.message.reply_text(
        "🤖 GOLD SNIPER ULTRA MAX\n\n"
        "Бот запущен.\n"
        "Доступ есть только у тебя.\n\n"
        "/signal — получить сигнал\n"
        "/status — анализ рынка\n"
        "/trade — текущая сделка\n"
        "/help — помощь"
    )


# ==========================================================
# TELEGRAM: /HELP
# ==========================================================
async def help_command(update, context):
    if not await admin_only(update):
        return

    await update.message.reply_text(
        "📚 КОМАНДЫ GOLD SNIPER\n\n"
        "/start — запуск\n"
        "/signal — новый сигнал\n"
        "/status — анализ рынка\n"
        "/trade — текущая сделка\n"
        "/help — помощь\n\n"
        "Сейчас бот работает только для владельца."
    )


# ==========================================================
# TELEGRAM: /SIGNAL
# ==========================================================
async def signal_command(update, context):
    global active_trade
    global last_signal_time

    if not await admin_only(update):
        return

    if active_trade and not active_trade["closed"]:
        await update.message.reply_text(
            "⚠️ Уже есть активный сигнал.\n"
            "Используй /trade для проверки."
        )
        return

    await update.message.reply_text(
        "⏳ Анализирую золото M5, M15 и H1..."
    )

    try:
        market = await asyncio.to_thread(get_market)
        signal = make_signal(market)

        if not signal:
            await update.message.reply_text(
                "⏳ Сильного сигнала пока нет.\n"
                "Лучше подождать подтверждения."
            )
            return

        await publish_signal(context.application, signal)

        last_signal_time = time.time()

    except Exception as error:
        logger.exception("Ошибка /signal")

        await update.message.reply_text(
            "❌ Ошибка анализа:\n" + str(error)
        )


# ==========================================================
# TELEGRAM: /STATUS
# ==========================================================
async def status_command(update, context):
    if not await admin_only(update):
        return

    await update.message.reply_text(
        "⏳ Проверяю рынок..."
    )

    try:
        market = await asyncio.to_thread(get_market)

        text = (
            "📊 GOLD SNIPER — АНАЛИЗ\n"
            "━━━━━━━━━━━━━━━━━━\n\n"
            f"Тренд: {trend_name(market)}\n\n"
        )

        for timeframe in ["M5", "M15", "H1"]:
            item = market[timeframe]

            text += (
                f"📈 {timeframe}\n"
                f"Цена: {item['price']:.2f}\n"
                f"Score: {item['score']}\n"
                f"RSI: {item['rsi']:.1f}\n"
                f"ADX: {item['adx']:.1f}\n\n"
            )

        await update.message.reply_text(text)

    except Exception as error:
        logger.exception("Ошибка /status")

        await update.message.reply_text(
            "❌ Ошибка:\n" + str(error)
        )


# ==========================================================
# TELEGRAM: /TRADE
# ==========================================================
async def trade_command(update, context):
    if not await admin_only(update):
        return

    if not active_trade or active_trade["closed"]:
        await update.message.reply_text(
            "Сейчас нет активной сделки."
        )
        return

    await update.message.reply_text(
        trade_update_text(active_trade)
    )


# ==========================================================
# ОТСЛЕЖИВАНИЕ ИЗМЕНЕНИЯ ТРЕНДА
# ==========================================================
async def check_trend(application, market):
    global confirmed_trend
    global candidate_trend
    global candidate_count
    global last_m5_bar

    current_bar = market["M5"]["time"]

    if current_bar == last_m5_bar:
        return

    last_m5_bar = current_bar

    trend = trend_name(market)

    if confirmed_trend is None:
        confirmed_trend = trend
        candidate_trend = trend
        candidate_count = 0
        return

    if trend == confirmed_trend:
        candidate_trend = trend
        candidate_count = 0
        return

    if trend == candidate_trend:
        candidate_count += 1
    else:
        candidate_trend = trend
        candidate_count = 1

    # Подтверждение на двух новых закрытых свечах M5
    if candidate_count >= 2:
        confirmed_trend = trend
        candidate_count = 0

        message = (
            "🔔 ИЗМЕНЕНИЕ ТРЕНДА ЗОЛОТА\n\n"
            f"Новый тренд: {trend}\n\n"
            "Проверь график перед входом."
        )

        for destination in get_destinations():
            try:
                await application.bot.send_message(
                    chat_id=destination,
                    text=message,
                )

            except Exception as error:
                logger.warning(
                    "Ошибка отправки тренда: %s",
                    error,
                )


# ==========================================================
# АВТОМАТИЧЕСКИЙ СКАНЕР
# ==========================================================
async def scanner(application):
    global active_trade
    global last_signal_time

    logger.info("Автоматический сканер запущен")

    while True:
        try:
            market = await asyncio.to_thread(get_market)

            await check_trend(
                application,
                market,
            )

            if active_trade and not active_trade["closed"]:
                await check_trade(
                    application,
                    market,
                )

            if (
                (not active_trade or active_trade["closed"])
                and time.time() - last_signal_time >= SIGNAL_COOLDOWN
            ):
                signal = make_signal(market)

                if signal:
                    await publish_signal(
                        application,
                        signal,
                    )

                    last_signal_time = time.time()

        except Exception as error:
            logger.exception(
                "Ошибка автоматического сканера: %s",
                error,
            )

        await asyncio.sleep(SCAN_SECONDS)


# ==========================================================
# ЗАПУСК СКАНЕРА ПОСЛЕ ЗАПУСКА TELEGRAM
# ==========================================================
async def post_init(application):
    application.create_task(
        scanner(application)
    )


# ==========================================================
# WEB SERVER ДЛЯ RENDER
# ==========================================================
@app.route("/")
def home():
    return jsonify({
        "bot": "GOLD SNIPER ULTRA MAX",
        "status": "running",
    })


@app.route("/health")
def health():
    return jsonify({
        "ok": True,
    })


def run_web():
    port = int(
        os.environ.get("PORT", 10000)
    )

    app.run(
        host="0.0.0.0",
        port=port,
    )


# ==========================================================
# ГЛАВНЫЙ ЗАПУСК
# ==========================================================
def main():
    check_settings()

    threading.Thread(
        target=run_web,
        daemon=True,
    ).start()

    application = (
        Application.builder()
        .token(BOT_TOKEN)
        .post_init(post_init)
        .build()
    )

    application.add_handler(
        CommandHandler("start", start_command)
    )

    application.add_handler(
        CommandHandler("help", help_command)
    )

    application.add_handler(
        CommandHandler("signal", signal_command)
    )

    application.add_handler(
        CommandHandler("status", status_command)
    )

    application.add_handler(
        CommandHandler("trade", trade_command)
    )

    logger.info("GOLD SNIPER ULTRA MAX запускается")

    application.run_polling()


if __name__ == "__main__":
    main()
