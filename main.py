
import os
import asyncio
import logging
from datetime import datetime

import requests
from telegram import Update
from telegram.ext import (
    Application,
    CommandHandler,
    ContextTypes,
)

# ==========================================
# GOLD AI PRO — НАСТРОЙКИ
# ==========================================

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
TWELVE_DATA_API_KEY = os.getenv("TWELVE_DATA_API_KEY", "").strip()

SYMBOL = "XAU/USD"

TIMEFRAMES = {
    "M15": "15min",
    "H1": "1h",
    "H4": "4h",
}

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)

logger = logging.getLogger("GOLD_AI_PRO")


# ==========================================
# ПОЛУЧЕНИЕ СВЕЧЕЙ
# ==========================================

def get_candles(interval):
    url = "https://api.twelvedata.com/time_series"

    params = {
        "symbol": SYMBOL,
        "interval": interval,
        "outputsize": 250,
        "apikey": TWELVE_DATA_API_KEY,
        "format": "JSON",
    }

    response = requests.get(
        url,
        params=params,
        timeout=25,
    )

    response.raise_for_status()
    data = response.json()

    if "values" not in data:
        message = data.get("message", "Нет данных")
        raise RuntimeError(message)

    candles = []

    for item in reversed(data["values"]):
        candles.append({
            "time": item["datetime"],
            "open": float(item["open"]),
            "high": float(item["high"]),
            "low": float(item["low"]),
            "close": float(item["close"]),
        })

    if len(candles) < 210:
        raise RuntimeError(
            f"Недостаточно свечей для анализа: {len(candles)}"
        )

    return candles


# ==========================================
# ИНДИКАТОРЫ
# ==========================================

def ema(values, period):
    if len(values) < period:
        raise ValueError("Недостаточно данных для EMA")

    multiplier = 2 / (period + 1)

    result = [None] * (period - 1)

    current = sum(values[:period]) / period
    result.append(current)

    for price in values[period:]:
        current = (
            price * multiplier
            + current * (1 - multiplier)
        )
        result.append(current)

    return result


def rsi(values, period=14):
    if len(values) <= period:
        raise ValueError("Недостаточно данных для RSI")

    gains = []
    losses = []

    for i in range(1, len(values)):
        change = values[i] - values[i - 1]
        gains.append(max(change, 0))
        losses.append(max(-change, 0))

    avg_gain = sum(gains[:period]) / period
    avg_loss = sum(losses[:period]) / period

    result = [None] * period

    def calculate():
        if avg_loss == 0:
            return 100.0
        rs = avg_gain / avg_loss
        return 100 - (100 / (1 + rs))

    result.append(calculate())

    for i in range(period, len(gains)):
        avg_gain = (
            avg_gain * (period - 1) + gains[i]
        ) / period

        avg_loss = (
            avg_loss * (period - 1) + losses[i]
        ) / period

        if avg_loss == 0:
            result.append(100.0)
        else:
            rs = avg_gain / avg_loss
            result.append(100 - (100 / (1 + rs)))

    return result


def macd(values):
    fast = ema(values, 12)
    slow = ema(values, 26)

    line = []

    for a, b in zip(fast, slow):
        if a is None or b is None:
            line.append(None)
        else:
            line.append(a - b)

    valid = [x for x in line if x is not None]

    signal_valid = ema(valid, 9)

    signal = [None] * (len(line) - len(signal_valid))
    signal.extend(signal_valid)

    return line, signal


def atr(candles, period=14):
    true_ranges = []

    for i in range(1, len(candles)):
        high = candles[i]["high"]
        low = candles[i]["low"]
        previous_close = candles[i - 1]["close"]

        tr = max(
            high - low,
            abs(high - previous_close),
            abs(low - previous_close),
        )

        true_ranges.append(tr)

    if len(true_ranges) < period:
        raise ValueError("Недостаточно данных для ATR")

    current = sum(true_ranges[:period]) / period

    for value in true_ranges[period:]:
        current = (
            current * (period - 1) + value
        ) / period

    return current


# ==========================================
# АНАЛИЗ ОДНОГО ТАЙМФРЕЙМА
# ==========================================

def analyze_timeframe(candles):
    closes = [x["close"] for x in candles]

    ema20 = ema(closes, 20)[-1]
    ema50 = ema(closes, 50)[-1]
    ema200 = ema(closes, 200)[-1]

    current_rsi = rsi(closes, 14)[-1]

    macd_line, macd_signal = macd(closes)

    current_macd = macd_line[-1]
    current_signal = macd_signal[-1]

    price = closes[-1]

    bullish = (
        price > ema20
        and ema20 > ema50
        and ema50 > ema200
    )

    bearish = (
        price < ema20
        and ema20 < ema50
        and ema50 < ema200
    )

    return {
        "price": price,
        "ema20": ema20,
        "ema50": ema50,
        "ema200": ema200,
        "rsi": current_rsi,
        "macd": current_macd,
        "macd_signal": current_signal,
        "bullish": bullish,
        "bearish": bearish,
    }


# ==========================================
# ПОЛНЫЙ АНАЛИЗ ЗОЛОТА
# ==========================================

def analyze_gold():
    data = {}

    for name, interval in TIMEFRAMES.items():
        candles = get_candles(interval)
        data[name] = {
            "candles": candles,
            "indicators": analyze_timeframe(candles),
        }

    m15 = data["M15"]["indicators"]
    h1 = data["H1"]["indicators"]
    h4 = data["H4"]["indicators"]

    current_price = m15["price"]
    current_atr = atr(data["M15"]["candles"])

    buy_conditions = [
        m15["bullish"],
        h1["bullish"],
        h4["bullish"],
        50 < m15["rsi"] < 70,
        m15["macd"] > m15["macd_signal"],
    ]

    sell_conditions = [
        m15["bearish"],
        h1["bearish"],
        h4["bearish"],
        30 < m15["rsi"] < 50,
        m15["macd"] < m15["macd_signal"],
    ]

    buy_score = sum(buy_conditions)
    sell_score = sum(sell_conditions)

    if buy_score >= 5:
        direction = "BUY"
        stop_loss = current_price - current_atr * 1.5
        risk = current_price - stop_loss

        tp1 = current_price + risk
        tp2 = current_price + risk * 2
        tp3 = current_price + risk * 3

    elif sell_score >= 5:
        direction = "SELL"
        stop_loss = current_price + current_atr * 1.5
        risk = stop_loss - current_price

        tp1 = current_price - risk
        tp2 = current_price - risk * 2
        tp3 = current_price - risk * 3

    else:
        direction = "WAIT"
        stop_loss = None
        tp1 = None
        tp2 = None
        tp3 = None

    return {
        "direction": direction,
        "price": current_price,
        "rsi": m15["rsi"],
        "atr": current_atr,
        "buy_score": buy_score,
        "sell_score": sell_score,
        "stop_loss": stop_loss,
        "tp1": tp1,
        "tp2": tp2,
        "tp3": tp3,
        "m15": m15,
        "h1": h1,
        "h4": h4,
    }


# ==========================================
# ФОРМАТ СООБЩЕНИЯ
# ==========================================

def format_signal(result):
    direction = result["direction"]

    if direction == "BUY":
        title = "🟢 СИГНАЛ BUY"
    elif direction == "SELL":
        title = "🔴 СИГНАЛ SELL"
    else:
        title = "🟡 ОЖИДАНИЕ — WAIT"

    message = (
        "🥇 GOLD AI PRO\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"{title}\n\n"
        f"💰 Цена: {result['price']:.2f}\n"
        f"📊 RSI: {result['rsi']:.2f}\n"
        f"📏 ATR: {result['atr']:.2f}\n\n"
        "📈 Согласование условий:\n"
        f"BUY: {result['buy_score']}/5\n"
        f"SELL: {result['sell_score']}/5\n\n"
    )

    if direction != "WAIT":
        message += (
            f"🎯 Вход: {result['price']:.2f}\n"
            f"🛑 Stop Loss: {result['stop_loss']:.2f}\n"
            f"✅ Take Profit 1: {result['tp1']:.2f}\n"
            f"✅ Take Profit 2: {result['tp2']:.2f}\n"
            f"✅ Take Profit 3: {result['tp3']:.2f}\n\n"
        )
    else:
        message += (
            "Сейчас нет полного подтверждения.\n"
            "Не открывай сделку без подтверждения.\n\n"
        )

    message += (
        "⏱ Таймфреймы: M15 / H1 / H4\n"
        f"🕒 Время сервера: {datetime.utcnow():%Y-%m-%d %H:%M} UTC\n\n"
        "⚠️ Это технический анализ, не гарантия прибыли."
    )

    return message


# ==========================================
# TELEGRAM КОМАНДЫ
# ==========================================

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = (
        "🥇 Добро пожаловать в GOLD AI PRO!\n\n"
        "Я анализирую XAU/USD по индикаторам.\n\n"
        "Команды:\n"
        "/signal — получить сигнал\n"
        "/status — состояние бота\n"
        "/help — помощь\n\n"
        "Нажми /signal для анализа золота."
    )

    await update.message.reply_text(message)


async def signal(update: Update, context: ContextTypes.DEFAULT_TYPE):
    status = await update.message.reply_text(
        "⏳ Анализирую золото XAU/USD...\n"
        "Проверяю M15, H1 и H4."
    )

    try:
        result = await asyncio.to_thread(analyze_gold)
        message = format_signal(result)

        await status.edit_text(message)

    except Exception as error:
        logger.exception("Ошибка анализа")

        await status.edit_text(
            "⚠️ Не удалось получить сигнал.\n\n"
            f"Причина: {str(error)[:500]}\n\n"
            "Проверь API-ключ Twelve Data и попробуй позже."
        )


async def status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "🟢 GOLD AI PRO работает.\n\n"
        f"Инструмент: {SYMBOL}\n"
        "Таймфреймы: M15 / H1 / H4\n"
        "Индикаторы: EMA, RSI, MACD, ATR\n"
        "Режим: анализ по команде /signal"
    )


async def help_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    await update.message.reply_text(
        "📖 GOLD AI PRO — помощь\n\n"
        "/start — запуск\n"
        "/signal — анализ золота\n"
        "/status — статус бота\n"
        "/help — помощь\n\n"
        "Сигнал BUY или SELL появляется только "
        "при совпадении всех пяти условий."
    )


# ==========================================
# ЗАПУСК
# ==========================================

def main():
    if not BOT_TOKEN:
        raise RuntimeError("Не задан BOT_TOKEN")

    if not TWELVE_DATA_API_KEY:
        raise RuntimeError("Не задан TWELVE_DATA_API_KEY")

    application = (
        Application.builder()
        .token(BOT_TOKEN)
        .build()
    )

    application.add_handler(CommandHandler("start", start))
    application.add_handler(CommandHandler("signal", signal))
    application.add_handler(CommandHandler("status", status))
    application.add_handler(CommandHandler("help", help_command))

    logger.info("GOLD AI PRO запускается...")

    application.run_polling(
        drop_pending_updates=True,
        allowed_updates=Update.ALL_TYPES,
    )


if __name__ == "__main__":
    main()
