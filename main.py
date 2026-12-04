
import os
import asyncio
import logging
import sqlite3
from datetime import datetime, timezone

import requests
import pandas as pd
from telegram import Update
from telegram.ext import (
    Application,
    CommandHandler,
    ContextTypes,
)

# ==========================================
# НАСТРОЙКИ — КЛЮЧИ ДОБАВИТЬ В RENDER
# ==========================================

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
API_KEY = os.getenv("TWELVE_DATA_API_KEY", "").strip()

CHANNEL_IDS = [
    x.strip() for x in os.getenv("CHANNEL_IDS", "").split(",") if x.strip()
]

SYMBOL = "XAU/USD"
SCAN_SECONDS = 90
COOLDOWN_MINUTES = 45
DB_PATH = os.getenv("DB_PATH", "gold_sniper.db")

logging.basicConfig(
    format="%(asctime)s %(levelname)s %(message)s",
    level=logging.INFO
)
logger = logging.getLogger("GOLD_SNIPER")

subscribers = set()
last_signal_time = None
last_signal = None


# ==========================================
# БАЗА ДАННЫХ
# ==========================================

def init_db():
    with sqlite3.connect(DB_PATH) as db:
        db.execute("""
            CREATE TABLE IF NOT EXISTS signals (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                time TEXT,
                direction TEXT,
                entry REAL,
                sl REAL,
                tp1 REAL,
                tp2 REAL,
                tp3 REAL
            )
        """)


def save_signal(direction, entry, sl, tp1, tp2, tp3):
    with sqlite3.connect(DB_PATH) as db:
        db.execute("""
            INSERT INTO signals
            (time, direction, entry, sl, tp1, tp2, tp3)
            VALUES (?, ?, ?, ?, ?, ?, ?)
        """, (
            datetime.now(timezone.utc).isoformat(),
            direction, entry, sl, tp1, tp2, tp3
        ))


def get_stats():
    with sqlite3.connect(DB_PATH) as db:
        count = db.execute(
            "SELECT COUNT(*) FROM signals"
        ).fetchone()[0]
    return count


# ==========================================
# ПОЛУЧЕНИЕ ЦЕНЫ
# ==========================================

def get_candles(interval):
    url = "https://api.twelvedata.com/time_series"

    params = {
        "symbol": SYMBOL,
        "interval": interval,
        "outputsize": 180,
        "apikey": API_KEY,
        "format": "JSON"
    }

    response = requests.get(url, params=params, timeout=20)
    response.raise_for_status()
    data = response.json()

    if "values" not in data:
        raise ValueError(data.get("message", "Нет данных от Twelve Data"))

    df = pd.DataFrame(data["values"])

    for col in ["open", "high", "low", "close"]:
        df[col] = pd.to_numeric(df[col], errors="coerce")

    df["datetime"] = pd.to_datetime(df["datetime"])
    df = df.sort_values("datetime").dropna()

    # Последняя свеча может быть ещё открыта.
    # Используем только завершённые свечи.
    if len(df) < 3:
        raise ValueError("Недостаточно свечей")

    return df.iloc[:-1].reset_index(drop=True)


# ==========================================
# ИНДИКАТОРЫ
# ==========================================

def add_indicators(df):
    df = df.copy()

    close = df["close"]
    high = df["high"]
    low = df["low"]

    df["ema20"] = close.ewm(span=20, adjust=False).mean()
    df["ema50"] = close.ewm(span=50, adjust=False).mean()
    df["ema200"] = close.ewm(span=200, adjust=False).mean()

    delta = close.diff()
    gain = delta.clip(lower=0)
    loss = -delta.clip(upper=0)

    avg_gain = gain.ewm(alpha=1/14, adjust=False).mean()
    avg_loss = loss.ewm(alpha=1/14, adjust=False).mean()

    rs = avg_gain / avg_loss.replace(0, float("nan"))
    df["rsi"] = 100 - (100 / (1 + rs))
    df["rsi"] = df["rsi"].fillna(50)

    ema12 = close.ewm(span=12, adjust=False).mean()
    ema26 = close.ewm(span=26, adjust=False).mean()

    df["macd"] = ema12 - ema26
    df["macd_signal"] = df["macd"].ewm(
        span=9, adjust=False
    ).mean()

    previous_close = close.shift(1)

    tr = pd.concat([
        high - low,
        (high - previous_close).abs(),
        (low - previous_close).abs()
    ], axis=1).max(axis=1)

    df["atr"] = tr.ewm(span=14, adjust=False).mean()

    up = high.diff()
    down = -low.diff()

    plus_dm = up.where((up > down) & (up > 0), 0)
    minus_dm = down.where((down > up) & (down > 0), 0)

    atr14 = tr.ewm(alpha=1/14, adjust=False).mean()

    plus_di = 100 * plus_dm.ewm(
        alpha=1/14, adjust=False
    ).mean() / atr14

    minus_di = 100 * minus_dm.ewm(
        alpha=1/14, adjust=False
    ).mean() / atr14

    dx = 100 * (plus_di - minus_di).abs() / (
        plus_di + minus_di
    ).replace(0, float("nan"))

    df["adx"] = dx.ewm(alpha=1/14, adjust=False).mean()
    df["plus_di"] = plus_di
    df["minus_di"] = minus_di

    return df.dropna()


# ==========================================
# АНАЛИЗ ТРЁХ ТАЙМФРЕЙМОВ
# ==========================================

def analyze_market():
    m5 = add_indicators(get_candles("5min"))
    m15 = add_indicators(get_candles("15min"))
    h1 = add_indicators(get_candles("1h"))

    a = m5.iloc[-1]
    b = m15.iloc[-1]
    c = h1.iloc[-1]

    buy_score = 0
    sell_score = 0

    # M5 — основной сигнал
    if a.ema20 > a.ema50:
        buy_score += 2
    if a.ema20 < a.ema50:
        sell_score += 2

    if a.ema50 > a.ema200:
        buy_score += 1
    if a.ema50 < a.ema200:
        sell_score += 1

    if a.macd > a.macd_signal:
        buy_score += 1
    if a.macd < a.macd_signal:
        sell_score += 1

    if 52 <= a.rsi <= 68:
        buy_score += 1
    if 32 <= a.rsi <= 48:
        sell_score += 1

    # Подтверждение M15
    if b.ema20 > b.ema50:
        buy_score += 2
    if b.ema20 < b.ema50:
        sell_score += 2

    # Подтверждение H1
    if c.ema20 > c.ema50:
        buy_score += 2
    if c.ema20 < c.ema50:
        sell_score += 2

    # Сила тренда
    if a.adx >= 18:
        if a.plus_di > a.minus_di:
            buy_score += 1
        elif a.minus_di > a.plus_di:
            sell_score += 1

    entry = float(a.close)
    atr = float(a.atr)

    if atr <= 0:
        return None

    # Не открываем сигнал при слабом подтверждении
    if buy_score >= 7 and buy_score - sell_score >= 4:
        direction = "BUY"
        sl = entry - atr * 1.5
        tp1 = entry + atr * 1.0
        tp2 = entry + atr * 2.0
        tp3 = entry + atr * 3.0

    elif sell_score >= 7 and sell_score - buy_score <= -4:
        direction = "SELL"
        sl = entry + atr * 1.5
        tp1 = entry - atr * 1.0
        tp2 = entry - atr * 2.0
        tp3 = entry - atr * 3.0

    else:
        return None

    return {
        "direction": direction,
        "entry": entry,
        "sl": sl,
        "tp1": tp1,
        "tp2": tp2,
        "tp3": tp3,
        "buy_score": buy_score,
        "sell_score": sell_score,
        "rsi": float(a.rsi),
        "adx": float(a.adx),
        "candle": str(a.datetime)
    }


# ==========================================
# ФОРМИРОВАНИЕ СИГНАЛА
# ==========================================

def format_signal(s):
    return (
        "🎯 GOLD SNIPER PRO\n"
        "━━━━━━━━━━━━━━━━\n"
        f"📊 Инструмент: {SYMBOL}\n"
        f"📈 Направление: {s['direction']}\n\n"
        f"💰 Вход: {s['entry']:.2f}\n"
        f"🛑 Stop Loss: {s['sl']:.2f}\n\n"
        f"🥇 TP1: {s['tp1']:.2f}\n"
        f"🥈 TP2: {s['tp2']:.2f}\n"
        f"🥉 TP3: {s['tp3']:.2f}\n\n"
        f"RSI: {s['rsi']:.1f}\n"
        f"ADX: {s['adx']:.1f}\n"
        f"Подтверждение BUY: {s['buy_score']}\n"
        f"Подтверждение SELL: {s['sell_score']}\n\n"
        f"🕯 Свеча: {s['candle']}\n"
        "⚠️ Сигнал не гарантирует прибыль.\n"
        "Проверяй цену у своего брокера."
    )


# ==========================================
# TELEGRAM КОМАНДЫ
# ==========================================

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    subscribers.add(chat_id)

    await update.message.reply_text(
        "🤖 GOLD SNIPER PRO запущен!\n\n"
        "Я анализирую XAU/USD.\n\n"
        "Команды:\n"
        "/signal — анализ рынка сейчас\n"
        "/status — состояние бота\n"
        "/stats — количество сигналов\n"
        "/help — помощь\n\n"
        "Сначала используй демо-счёт."
    )


async def signal_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("🔎 Анализирую золото...")

    try:
        result = await asyncio.to_thread(analyze_market)

        if result is None:
            await update.message.reply_text(
                "⏳ Сейчас нет сильного подтверждённого сигнала.\n"
                "Лучше подождать."
            )
            return

        await update.message.reply_text(format_signal(result))

    except Exception as e:
        logger.exception("Ошибка анализа")
        await update.message.reply_text(
            f"❌ Не удалось получить данные: {str(e)[:250]}"
        )


async def status_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "🟢 GOLD SNIPER PRO работает.\n"
        f"Инструмент: {SYMBOL}\n"
        f"Проверка: каждые {SCAN_SECONDS} секунд\n"
        "Таймфреймы: M5 / M15 / H1"
    )


async def stats_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        f"📊 Сохранено сигналов: {get_stats()}\n"
        "Это количество созданных сигналов, а не прибыльных сделок."
    )


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "/start — запуск\n"
        "/signal — анализ золота\n"
        "/status — состояние бота\n"
        "/stats — статистика\n"
        "/help — помощь"
    )


# ==========================================
# АВТОМАТИЧЕСКИЙ СКАНЕР
# ==========================================

async def scanner(app: Application):
    global last_signal_time, last_signal

    while True:
        try:
            result = await asyncio.to_thread(analyze_market)

            if result:
                now = datetime.now(timezone.utc)

                candle_key = result["candle"]
                previous_key = (
                    last_signal.get("candle") if last_signal else None
                )

                cooldown_ok = (
                    last_signal_time is None or
                    (now - last_signal_time).total_seconds()
                    >= COOLDOWN_MINUTES * 60
                )

                if candle_key != previous_key and cooldown_ok:
                    message = format_signal(result)

                    save_signal(
                        result["direction"],
                        result["entry"],
                        result["sl"],
                        result["tp1"],
                        result["tp2"],
                        result["tp3"]
                    )

                    recipients = set(subscribers)

                    for channel in CHANNEL_IDS:
                        recipients.add(channel)

                    for chat_id in recipients:
                        try:
                            await app.bot.send_message(
                                chat_id=chat_id,
                                text=message
                            )
                        except Exception:
                            logger.exception(
                                "Не удалось отправить сообщение: %s",
                                chat_id
                            )

                    last_signal_time = now
                    last_signal = result

        except Exception:
            logger.exception("Ошибка автоматического сканера")

        await asyncio.sleep(SCAN_SECONDS)


async def post_init(app: Application):
    asyncio.create_task(scanner(app))


# ==========================================
# ЗАПУСК
# ==========================================

def main():
    if not BOT_TOKEN:
        raise RuntimeError("Не задан BOT_TOKEN в Environment")

    if not API_KEY:
        raise RuntimeError("Не задан TWELVE_DATA_API_KEY в Environment")

    init_db()

    print("Goodbye")
    logger.info("GOLD SNIPER PRO запускается")

    app = (
        Application.builder()
        .token(BOT_TOKEN)
        .post_init(post_init)
        .build()
    )

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("signal", signal_command))
    app.add_handler(CommandHandler("status", status_command))
    app.add_handler(CommandHandler("stats", stats_command))
    app.add_handler(CommandHandler("help", help_command))

    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
