import os
import json
import time
import logging
import asyncio
from datetime import datetime, timezone

import requests
import pandas as pd

from telegram import Update
from telegram.ext import (
    Application,
    CommandHandler,
    ContextTypes,
)

# ============================================================
# GOLD AI PRO — ACTIVE MODE
# XAU/USD | M15 + H1 + H4 | EMA + RSI + MACD + ATR
# ============================================================

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
TWELVE_DATA_API_KEY = os.getenv("TWELVE_DATA_API_KEY", "").strip()

SYMBOL = os.getenv("SYMBOL", "XAU/USD").strip()
AUTO_INTERVAL_SECONDS = 15 * 60
CACHE_TTL_SECONDS = 5 * 60
STALE_CACHE_SECONDS = 30 * 60
OUTPUTSIZE = 220
SUBSCRIBERS_FILE = "subscribers.json"

logging.basicConfig(
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger("GOLD_AI_PRO")

# Cache format: {interval: {"time": unix_time, "data": DataFrame}}
CANDLE_CACHE = {}
LAST_AUTO_SIGNAL_KEY = None


class MarketDataError(Exception):
    pass


def load_subscribers():
    try:
        with open(SUBSCRIBERS_FILE, "r", encoding="utf-8") as file:
            data = json.load(file)
        return set(int(item) for item in data)
    except (FileNotFoundError, json.JSONDecodeError, TypeError, ValueError):
        return set()


def save_subscribers(subscribers):
    try:
        with open(SUBSCRIBERS_FILE, "w", encoding="utf-8") as file:
            json.dump(sorted(int(item) for item in subscribers), file)
    except OSError:
        logger.exception("Could not save subscribers")


def fetch_candles(interval):
    """Get candles from Twelve Data, using cache to reduce API requests."""
    now = time.time()
    cached = CANDLE_CACHE.get(interval)

    if cached and now - cached["time"] < CACHE_TTL_SECONDS:
        return cached["data"].copy()

    params = {
        "symbol": SYMBOL,
        "interval": interval,
        "outputsize": OUTPUTSIZE,
        "apikey": TWELVE_DATA_API_KEY,
        "format": "JSON",
    }

    try:
        response = requests.get(
            "https://api.twelvedata.com/time_series",
            params=params,
            timeout=25,
        )

        if response.status_code == 429:
            if cached and now - cached["time"] < STALE_CACHE_SECONDS:
                logger.warning("Twelve Data rate limit; using cached %s candles", interval)
                return cached["data"].copy()
            raise MarketDataError(
                "Twelve Data ограничил запросы (ошибка 429). "
                "Подожди несколько минут или проверь лимит API."
            )

        response.raise_for_status()
        payload = response.json()

    except requests.RequestException as exc:
        if cached and now - cached["time"] < STALE_CACHE_SECONDS:
            logger.warning("Network error; using cached %s candles: %s", interval, exc)
            return cached["data"].copy()
        raise MarketDataError(f"Не удалось получить данные {interval}: {exc}") from exc

    if "values" not in payload:
        message = payload.get("message", "Неизвестная ошибка Twelve Data")
        code = payload.get("code", "")
        if cached and now - cached["time"] < STALE_CACHE_SECONDS:
            logger.warning("API error; using cached %s candles: %s", interval, message)
            return cached["data"].copy()
        raise MarketDataError(f"Twelve Data: {message} (код {code})")

    df = pd.DataFrame(payload["values"])
    required = ["datetime", "open", "high", "low", "close"]
    if any(column not in df.columns for column in required):
        raise MarketDataError(f"В ответе API нет нужных колонок для {interval}.")

    for column in ["open", "high", "low", "close"]:
        df[column] = pd.to_numeric(df[column], errors="coerce")

    df["datetime"] = pd.to_datetime(df["datetime"], errors="coerce")
    df = df.dropna(subset=required).sort_values("datetime").reset_index(drop=True)

    # Не используем последнюю свечу: она может быть ещё не закрыта.
    if len(df) > 2:
        df = df.iloc[:-1].copy()

    if len(df) < 205:
        raise MarketDataError(
            f"Недостаточно свечей для {interval}: получено {len(df)}, нужно минимум 205."
        )

    CANDLE_CACHE[interval] = {"time": now, "data": df.copy()}
    return df


def add_indicators(df):
    df = df.copy()

    df["ema20"] = df["close"].ewm(span=20, adjust=False).mean()
    df["ema50"] = df["close"].ewm(span=50, adjust=False).mean()
    df["ema200"] = df["close"].ewm(span=200, adjust=False).mean()

    delta = df["close"].diff()
    gain = delta.clip(lower=0)
    loss = -delta.clip(upper=0)

    avg_gain = gain.ewm(alpha=1 / 14, adjust=False, min_periods=14).mean()
    avg_loss = loss.ewm(alpha=1 / 14, adjust=False, min_periods=14).mean()
    rs = avg_gain / avg_loss.replace(0, 1e-10)
    df["rsi"] = 100 - (100 / (1 + rs))

    ema12 = df["close"].ewm(span=12, adjust=False).mean()
    ema26 = df["close"].ewm(span=26, adjust=False).mean()
    df["macd"] = ema12 - ema26
    df["macd_signal"] = df["macd"].ewm(span=9, adjust=False).mean()

    previous_close = df["close"].shift(1)
    tr1 = df["high"] - df["low"]
    tr2 = (df["high"] - previous_close).abs()
    tr3 = (df["low"] - previous_close).abs()
    df["tr"] = pd.concat([tr1, tr2, tr3], axis=1).max(axis=1)
    df["atr"] = df["tr"].ewm(alpha=1 / 14, adjust=False, min_periods=14).mean()

    return df


def score_timeframe(df):
    """Returns a directional score from -5 (bearish) to +5 (bullish)."""
    df = add_indicators(df)
    row = df.iloc[-1]

    score = 0
    reasons = []

    if row["ema20"] > row["ema50"]:
        score += 1
        reasons.append("EMA20 выше EMA50")
    elif row["ema20"] < row["ema50"]:
        score -= 1
        reasons.append("EMA20 ниже EMA50")

    if row["ema50"] > row["ema200"]:
        score += 1
        reasons.append("EMA50 выше EMA200")
    elif row["ema50"] < row["ema200"]:
        score -= 1
        reasons.append("EMA50 ниже EMA200")

    if row["close"] > row["ema20"]:
        score += 1
        reasons.append("цена выше EMA20")
    elif row["close"] < row["ema20"]:
        score -= 1
        reasons.append("цена ниже EMA20")

    if row["rsi"] >= 52:
        score += 1
        reasons.append(f"RSI {row['rsi']:.1f} — бычий")
    elif row["rsi"] <= 48:
        score -= 1
        reasons.append(f"RSI {row['rsi']:.1f} — медвежий")
    else:
        reasons.append(f"RSI {row['rsi']:.1f} — нейтральный")

    if row["macd"] > row["macd_signal"]:
        score += 1
        reasons.append("MACD выше сигнальной линии")
    elif row["macd"] < row["macd_signal"]:
        score -= 1
        reasons.append("MACD ниже сигнальной линии")

    return {
        "score": score,
        "close": float(row["close"]),
        "atr": float(row["atr"]),
        "rsi": float(row["rsi"]),
        "candle_time": str(row["datetime"]),
        "reasons": reasons,
    }


def analyze_market():
    m15 = score_timeframe(fetch_candles("15min"))
    h1 = score_timeframe(fetch_candles("1h"))
    h4 = score_timeframe(fetch_candles("4h"))

    # Active mode: M15 has the greatest weight, H1 and H4 confirm direction.
    total_score = (m15["score"] * 2.0) + (h1["score"] * 1.5) + h4["score"]

    direction = "WAIT"
    if total_score >= 6.5 and m15["score"] >= 2 and (h1["score"] + h4["score"]) >= -2:
        direction = "BUY"
    elif total_score <= -6.5 and m15["score"] <= -2 and (h1["score"] + h4["score"]) <= 2:
        direction = "SELL"

    entry = m15["close"]
    atr = m15["atr"]

    if atr <= 0 or pd.isna(atr):
        raise MarketDataError("Не удалось рассчитать ATR. Попробуй позже.")

    if direction == "BUY":
        stop_loss = entry - (1.5 * atr)
        risk = entry - stop_loss
        tp1 = entry + risk
        tp2 = entry + (1.8 * risk)
        tp3 = entry + (2.5 * risk)
    elif direction == "SELL":
        stop_loss = entry + (1.5 * atr)
        risk = stop_loss - entry
        tp1 = entry - risk
        tp2 = entry - (1.8 * risk)
        tp3 = entry - (2.5 * risk)
    else:
        stop_loss = tp1 = tp2 = tp3 = None

    return {
        "direction": direction,
        "entry": entry,
        "stop_loss": stop_loss,
        "tp1": tp1,
        "tp2": tp2,
        "tp3": tp3,
        "atr": atr,
        "total_score": total_score,
        "m15": m15,
        "h1": h1,
        "h4": h4,
        "signal_key": f"{direction}-{m15['candle_time']}",
        "checked_at": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
    }


def format_signal(result):
    direction = result["direction"]
    direction_text = {
        "BUY": "🟢 BUY — ПОКУПКА",
        "SELL": "🔴 SELL — ПРОДАЖА",
        "WAIT": "🟡 WAIT — ЖДАТЬ",
    }[direction]

    lines = [
        "🥇 GOLD AI PRO — АКТИВНЫЙ РЕЖИМ",
        "",
        direction_text,
        f"Инструмент: {SYMBOL}",
        f"Время анализа: {result['checked_at']}",
        "",
        f"Цена: {result['entry']:.2f}",
        f"Баланс сигналов: {result['total_score']:+.1f}",
        "",
        "ПОДТВЕРЖДЕНИЕ ПО ТАЙМФРЕЙМАМ:",
        f"M15: {result['m15']['score']:+d}/5 | RSI {result['m15']['rsi']:.1f}",
        f"H1:  {result['h1']['score']:+d}/5 | RSI {result['h1']['rsi']:.1f}",
        f"H4:  {result['h4']['score']:+d}/5 | RSI {result['h4']['rsi']:.1f}",
    ]

    if direction in ("BUY", "SELL"):
        lines += [
            "",
            f"Вход: {result['entry']:.2f}",
            f"Stop Loss: {result['stop_loss']:.2f}",
            f"Take Profit 1: {result['tp1']:.2f}",
            f"Take Profit 2: {result['tp2']:.2f}",
            f"Take Profit 3: {result['tp3']:.2f}",
            "",
            f"ATR M15: {result['atr']:.2f}",
        ]
    else:
        lines += [
            "",
            "Сейчас нет достаточного подтверждения для входа.",
            "Лучше дождаться следующей проверки.",
        ]

    lines += [
        "",
        "Причины M15:",
        *[f"• {reason}" for reason in result["m15"]["reasons"]],
        "",
        "⚠️ Сигнал является техническим анализом, а не гарантией прибыли. "
        "Проверяй спред и риск перед сделкой.",
    ]

    return "\n".join(lines)


async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "🥇 GOLD AI PRO запущен!\n\n"
        "Активный режим анализирует XAU/USD по M15, H1 и H4.\n\n"
        "Команды:\n"
        "/signal — получить сигнал сейчас\n"
        "/status — состояние бота\n"
        "/auto_on — включить авто-сигналы каждые 15 минут\n"
        "/auto_off — выключить авто-сигналы\n"
        "/help — помощь"
    )


async def signal_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = await update.message.reply_text("⏳ Анализирую XAU/USD. Подожди...")
    try:
        result = await asyncio.to_thread(analyze_market)
        await message.edit_text(format_signal(result))
    except Exception as exc:
        logger.exception("Signal analysis failed")
        await message.edit_text(f"⚠️ Не удалось получить сигнал:\n{exc}")


async def status_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    api_status = "настроен" if TWELVE_DATA_API_KEY else "НЕ настроен"
    bot_status = "настроен" if BOT_TOKEN else "НЕ настроен"
    subscribers = load_subscribers()

    cache_lines = []
    now = time.time()
    for interval in ("15min", "1h", "4h"):
        item = CANDLE_CACHE.get(interval)
        if item:
            age = int(now - item["time"])
            cache_lines.append(f"{interval}: кэш {age} сек. назад")
        else:
            cache_lines.append(f"{interval}: данных пока нет")

    text = (
        "🥇 GOLD AI PRO — СТАТУС\n\n"
        f"Telegram BOT_TOKEN: {bot_status}\n"
        f"Twelve Data API: {api_status}\n"
        f"Инструмент: {SYMBOL}\n"
        "Режим: ACTIVE\n"
        f"Авто-проверка: каждые {AUTO_INTERVAL_SECONDS // 60} минут\n"
        f"Подписчиков на авто-сигналы: {len(subscribers)}\n\n"
        "Кэш данных:\n" + "\n".join(cache_lines)
    )
    await update.message.reply_text(text)


async def auto_on_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    subscribers = load_subscribers()
    subscribers.add(update.effective_chat.id)
    save_subscribers(subscribers)
    await update.message.reply_text(
        "✅ Авто-сигналы включены для этого чата.\n"
        "Бот будет проверять рынок каждые 15 минут и отправлять только BUY/SELL."
    )


async def auto_off_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    subscribers = load_subscribers()
    subscribers.discard(update.effective_chat.id)
    save_subscribers(subscribers)
    await update.message.reply_text("🔕 Авто-сигналы выключены для этого чата.")


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "GOLD AI PRO — помощь\n\n"
        "/signal — анализ рынка прямо сейчас\n"
        "/status — проверить настройки и кэш\n"
        "/auto_on — включить автоматические сигналы\n"
        "/auto_off — отключить автоматические сигналы\n\n"
        "Активный режим использует M15 как основной таймфрейм, "
        "а H1 и H4 — для дополнительного подтверждения.\n"
        "Если подтверждения недостаточно, бот выдаёт WAIT."
    )


async def auto_scan(context: ContextTypes.DEFAULT_TYPE):
    global LAST_AUTO_SIGNAL_KEY

    subscribers = load_subscribers()
    if not subscribers:
        return

    try:
        result = await asyncio.to_thread(analyze_market)

        # Automatic alerts are sent only for BUY/SELL, not WAIT.
        if result["direction"] not in ("BUY", "SELL"):
            return

        if result["signal_key"] == LAST_AUTO_SIGNAL_KEY:
            return

        LAST_AUTO_SIGNAL_KEY = result["signal_key"]
        message = format_signal(result)

        for chat_id in list(subscribers):
            try:
                await context.bot.send_message(chat_id=chat_id, text=message)
            except Exception:
                logger.exception("Could not send auto signal to chat %s", chat_id)

    except Exception:
        logger.exception("Automatic market scan failed")


async def post_init(application: Application):
    # JobQueue is included by installing python-telegram-bot[job-queue].
    application.job_queue.run_repeating(
        auto_scan,
        interval=AUTO_INTERVAL_SECONDS,
        first=30,
        name="gold_ai_auto_scan",
    )
    logger.info("GOLD AI PRO started; automatic scan every 15 minutes")


def main():
    if not BOT_TOKEN:
        raise RuntimeError("Не задан BOT_TOKEN в переменных окружения.")
    if not TWELVE_DATA_API_KEY:
        raise RuntimeError("Не задан TWELVE_DATA_API_KEY в переменных окружения.")

    application = (
        Application.builder()
        .token(BOT_TOKEN)
        .post_init(post_init)
        .build()
    )

    application.add_handler(CommandHandler("start", start_command))
    application.add_handler(CommandHandler("signal", signal_command))
    application.add_handler(CommandHandler("status", status_command))
    application.add_handler(CommandHandler("auto_on", auto_on_command))
    application.add_handler(CommandHandler("auto_off", auto_off_command))
    application.add_handler(CommandHandler("help", help_command))

    logger.info("Starting GOLD AI PRO polling...")
    application.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
