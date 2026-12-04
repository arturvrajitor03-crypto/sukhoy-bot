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
# Data: XAUS chart API (Yahoo Finance proxy)
# No Twelve Data key required.
# ============================================================

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
SYMBOL = "xau"
DATA_URL = "https://xaus.com/api/v1/chart"
SOURCE_NAME = "XAUS chart API (Yahoo Finance proxy)"

AUTO_INTERVAL_SECONDS = 15 * 60
CACHE_TTL_SECONDS = 180
SUBSCRIBERS_FILE = "subscribers.json"
REQUEST_TIMEOUT = 25

TIMEFRAMES = {
    "M15": {"interval": "15m", "range": "5d"},
    "H1": {"interval": "1h", "range": "3mo"},
}

logging.basicConfig(
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger("GOLD_AI_PRO")

SESSION = requests.Session()
SESSION.headers.update({"User-Agent": "GOLD-AI-PRO/2.0"})
CANDLE_CACHE = {}
LAST_AUTO_SIGNAL_KEY = None


class MarketDataError(Exception):
    pass


def load_subscribers():
    try:
        with open(SUBSCRIBERS_FILE, "r", encoding="utf-8") as f:
            return set(int(x) for x in json.load(f))
    except (FileNotFoundError, json.JSONDecodeError, TypeError, ValueError):
        return set()


def save_subscribers(subscribers):
    with open(SUBSCRIBERS_FILE, "w", encoding="utf-8") as f:
        json.dump(sorted(int(x) for x in subscribers), f)


def fetch_candles(timeframe):
    now = time.time()
    cached = CANDLE_CACHE.get(timeframe)
    if cached and now - cached["fetched_at"] < CACHE_TTL_SECONDS:
        return cached["data"].copy(), cached["source_time"]

    if timeframe == "H4":
        h1, _ = fetch_candles("H1")
        h4 = (
            h1.set_index("dt")[["o", "h", "l", "c"]]
            .resample("4h")
            .agg({"o": "first", "h": "max", "l": "min", "c": "last"})
            .dropna()
            .reset_index()
        )
        if len(h4) < 60:
            raise MarketDataError("Недостаточно часовых свечей для расчёта H4.")
        source_time = h4["dt"].iloc[-1].to_pydatetime()
        CANDLE_CACHE["H4"] = {
            "fetched_at": time.time(),
            "data": h4.copy(),
            "source_time": source_time,
        }
        return h4, source_time

    settings = TIMEFRAMES[timeframe]
    params = {
        "symbol": SYMBOL,
        "range": settings["range"],
        "interval": settings["interval"],
    }

    try:
        response = SESSION.get(
            DATA_URL,
            params=params,
            timeout=REQUEST_TIMEOUT,
        )
        response.raise_for_status()
        payload = response.json()
    except (requests.RequestException, ValueError) as exc:
        if cached and now - cached["fetched_at"] < 20 * 60:
            logger.warning("Using cached %s candles after data error: %s", timeframe, exc)
            return cached["data"].copy(), cached["source_time"]
        raise MarketDataError(
            f"Не удалось получить данные {timeframe} от нового источника: {exc}"
        ) from exc

    # API chart endpoint documents OHLCV points as {t,o,h,l,c,v}.
    points = payload.get("points") if isinstance(payload, dict) else None
    if not points and isinstance(payload, dict):
        points = payload.get("data") or payload.get("values") or payload.get("candles")
    if not points and isinstance(payload, list):
        points = payload

    if not points:
        message = payload.get("message", "Источник не вернул свечи") if isinstance(payload, dict) else "Пустой ответ"
        raise MarketDataError(f"{timeframe}: {message}")

    df = pd.DataFrame(points)
    aliases = {
        "timestamp": "t",
        "time": "t",
        "datetime": "t",
        "open": "o",
        "high": "h",
        "low": "l",
        "close": "c",
        "volume": "v",
    }
    for old, new in aliases.items():
        if old in df.columns and new not in df.columns:
            df[new] = df[old]

    required = ["t", "o", "h", "l", "c"]
    if any(col not in df.columns for col in required):
        raise MarketDataError(
            f"Новый источник прислал неизвестный формат свечей для {timeframe}."
        )

    for col in ["o", "h", "l", "c"]:
        df[col] = pd.to_numeric(df[col], errors="coerce")

    # The API uses Unix timestamps for chart points.
    if pd.api.types.is_numeric_dtype(df["t"]):
        timestamp_unit = "ms" if float(df["t"].dropna().iloc[0]) > 10**12 else "s"
        df["dt"] = pd.to_datetime(df["t"], unit=timestamp_unit, utc=True, errors="coerce")
    else:
        df["dt"] = pd.to_datetime(df["t"], utc=True, errors="coerce")

    df = df.dropna(subset=["dt", "o", "h", "l", "c"])
    df = df.sort_values("dt").drop_duplicates("dt").reset_index(drop=True)

    # Ignore the newest potentially unfinished candle.
    if len(df) > 2:
        df = df.iloc[:-1].copy()

    minimum = 60
    if len(df) < minimum:
        raise MarketDataError(
            f"Недостаточно свечей {timeframe}: получено {len(df)}, нужно хотя бы {minimum}."
        )

    source_time = df["dt"].iloc[-1].to_pydatetime()
    CANDLE_CACHE[timeframe] = {
        "fetched_at": now,
        "data": df.copy(),
        "source_time": source_time,
    }
    return df, source_time


def calculate_indicators(df):
    df = df.copy()
    close = df["c"]

    df["ema20"] = close.ewm(span=20, adjust=False).mean()
    df["ema50"] = close.ewm(span=50, adjust=False).mean()
    df["ema200"] = close.ewm(span=200, adjust=False).mean()

    delta = close.diff()
    gain = delta.clip(lower=0)
    loss = -delta.clip(upper=0)
    avg_gain = gain.ewm(alpha=1 / 14, adjust=False, min_periods=14).mean()
    avg_loss = loss.ewm(alpha=1 / 14, adjust=False, min_periods=14).mean()
    rs = avg_gain / avg_loss.replace(0, 1e-10)
    df["rsi"] = 100 - (100 / (1 + rs))

    ema12 = close.ewm(span=12, adjust=False).mean()
    ema26 = close.ewm(span=26, adjust=False).mean()
    df["macd"] = ema12 - ema26
    df["macd_signal"] = df["macd"].ewm(span=9, adjust=False).mean()

    prev_close = close.shift(1)
    tr = pd.concat(
        [
            df["h"] - df["l"],
            (df["h"] - prev_close).abs(),
            (df["l"] - prev_close).abs(),
        ],
        axis=1,
    ).max(axis=1)
    df["atr"] = tr.ewm(alpha=1 / 14, adjust=False, min_periods=14).mean()
    return df


def score_timeframe(df):
    df = calculate_indicators(df)
    row = df.iloc[-1]
    score = 0
    reasons = []

    if row["ema20"] > row["ema50"]:
        score += 1
        reasons.append("EMA20 выше EMA50")
    else:
        score -= 1
        reasons.append("EMA20 ниже EMA50")

    if row["ema50"] > row["ema200"]:
        score += 1
        reasons.append("EMA50 выше EMA200")
    else:
        score -= 1
        reasons.append("EMA50 ниже EMA200")

    if row["c"] > row["ema20"]:
        score += 1
        reasons.append("цена выше EMA20")
    else:
        score -= 1
        reasons.append("цена ниже EMA20")

    if row["rsi"] >= 53:
        score += 1
        reasons.append(f"RSI {row['rsi']:.1f}: бычий импульс")
    elif row["rsi"] <= 47:
        score -= 1
        reasons.append(f"RSI {row['rsi']:.1f}: медвежий импульс")
    else:
        reasons.append(f"RSI {row['rsi']:.1f}: нейтральный")

    if row["macd"] > row["macd_signal"]:
        score += 1
        reasons.append("MACD выше сигнальной линии")
    else:
        score -= 1
        reasons.append("MACD ниже сигнальной линии")

    # Recent 20-bar breakout / support-resistance context.
    recent = df.iloc[-21:-1]
    resistance = float(recent["h"].max())
    support = float(recent["l"].min())
    close_price = float(row["c"])

    if close_price > resistance:
        score += 1
        reasons.append("цена пробила максимум последних 20 свечей")
    elif close_price < support:
        score -= 1
        reasons.append("цена пробила минимум последних 20 свечей")
    else:
        reasons.append("цена внутри диапазона поддержки/сопротивления")

    return {
        "score": score,
        "close": close_price,
        "atr": float(row["atr"]),
        "rsi": float(row["rsi"]),
        "candle_time": row["dt"].to_pydatetime(),
        "support": support,
        "resistance": resistance,
        "reasons": reasons,
    }


def analyze_market():
    results = {}
    for timeframe in ("M15", "H1", "H4"):
        candles, _ = fetch_candles(timeframe)
        results[timeframe] = score_timeframe(candles)

    m15, h1, h4 = results["M15"], results["H1"], results["H4"]
    total = m15["score"] * 2 + h1["score"] * 1.5 + h4["score"]

    direction = "WAIT"
    # Active mode, but require at least some H1/H4 agreement.
    if total >= 10 and m15["score"] >= 3 and h1["score"] >= 0 and h4["score"] >= -1:
        direction = "BUY"
    elif total <= -10 and m15["score"] <= -3 and h1["score"] <= 0 and h4["score"] <= 1:
        direction = "SELL"

    entry = m15["close"]
    atr = m15["atr"]
    if pd.isna(atr) or atr <= 0:
        raise MarketDataError("ATR не рассчитан. Попробуй позже.")

    sl = tp1 = tp2 = tp3 = None
    if direction == "BUY":
        sl = entry - 1.5 * atr
        risk = entry - sl
        tp1, tp2, tp3 = entry + risk, entry + 1.8 * risk, entry + 2.5 * risk
    elif direction == "SELL":
        sl = entry + 1.5 * atr
        risk = sl - entry
        tp1, tp2, tp3 = entry - risk, entry - 1.8 * risk, entry - 2.5 * risk

    newest = max(x["candle_time"] for x in results.values())
    now = datetime.now(timezone.utc)
    age_minutes = max(0, int((now - newest).total_seconds() / 60))

    # Do not generate a trading signal from obviously stale candles.
    if age_minutes > 120:
        direction = "WAIT"
        sl = tp1 = tp2 = tp3 = None

    return {
        "direction": direction,
        "entry": entry,
        "sl": sl,
        "tp1": tp1,
        "tp2": tp2,
        "tp3": tp3,
        "atr": atr,
        "total": total,
        "frames": results,
        "age_minutes": age_minutes,
        "signal_key": f"{direction}-{m15['candle_time'].isoformat()}",
        "checked_at": now.strftime("%Y-%m-%d %H:%M UTC"),
    }


def format_signal(result):
    direction = result["direction"]
    header = {
        "BUY": "🟢 BUY — ПОКУПКА",
        "SELL": "🔴 SELL — ПРОДАЖА",
        "WAIT": "🟡 WAIT — ЖДАТЬ",
    }[direction]

    m15, h1, h4 = result["frames"]["M15"], result["frames"]["H1"], result["frames"]["H4"]
    lines = [
        "🥇 GOLD AI PRO — ACTIVE",
        header,
        "Инструмент: XAU/USD spot chart proxy",
        f"Время анализа: {result['checked_at']}",
        f"Последняя свеча: примерно {result['age_minutes']} мин. назад",
        f"Источник: {SOURCE_NAME}",
        "",
        f"M15: {m15['score']:+d}/6 | RSI {m15['rsi']:.1f}",
        f"H1:  {h1['score']:+d}/6 | RSI {h1['rsi']:.1f}",
        f"H4:  {h4['score']:+d}/6 | RSI {h4['rsi']:.1f}",
        f"Суммарный балл: {result['total']:+.1f}",
        "",
        f"Цена последней свечи M15: {result['entry']:.2f}",
    ]

    if direction in ("BUY", "SELL"):
        lines += [
            f"Вход ориентир: {result['entry']:.2f}",
            f"Stop Loss: {result['sl']:.2f}",
            f"TP1: {result['tp1']:.2f}",
            f"TP2: {result['tp2']:.2f}",
            f"TP3: {result['tp3']:.2f}",
        ]
    else:
        lines += ["Входа пока нет: фильтры не подтвердили направление или данные устарели."]

    lines += [
        "",
        "Анализ M15:",
        *[f"• {reason}" for reason in m15["reasons"]],
        "",
        "⚠️ Источник графиков — прокси-данные, не котировка твоего брокера. "
        "Сверяй цену и спред у брокера перед входом. Сигналы не гарантируют прибыль.",
    ]
    return "\n".join(lines)


async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "🥇 GOLD AI PRO ACTIVE подключён.\n\n"
        "Источник: XAUS chart API, без Twelve Data API-ключа.\n"
        "Таймфреймы: M15, H1, H4.\n\n"
        "/signal — анализ сейчас\n"
        "/status — статус источника и бота\n"
        "/auto_on — авто-сигналы каждые 15 минут\n"
        "/auto_off — выключить авто-сигналы\n"
        "/help — помощь"
    )


async def signal_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = await update.message.reply_text("⏳ Получаю свечи золота и проверяю рынок...")
    try:
        result = await asyncio.to_thread(analyze_market)
        await msg.edit_text(format_signal(result))
    except Exception as exc:
        logger.exception("Signal error")
        await msg.edit_text(f"⚠️ Не удалось получить анализ:\n{exc}")


async def status_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    subscribers = load_subscribers()
    lines = [
        "🥇 GOLD AI PRO — STATUS",
        "Telegram: подключён",
        "Источник: XAUS chart API (Yahoo Finance proxy)",
        "Twelve Data: НЕ используется",
        "API-ключ котировок: не требуется",
        f"Авто-проверка: каждые {AUTO_INTERVAL_SECONDS // 60} минут",
        f"Подписчиков: {len(subscribers)}",
        "",
        "Кэш:",
    ]
    now = time.time()
    for tf in ("M15", "H1", "H4"):
        item = CANDLE_CACHE.get(tf)
        if item:
            lines.append(f"{tf}: загружен {int(now - item['fetched_at'])} сек. назад")
        else:
            lines.append(f"{tf}: ещё не загружен")
    await update.message.reply_text("\n".join(lines))


async def auto_on_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    subscribers = load_subscribers()
    subscribers.add(update.effective_chat.id)
    save_subscribers(subscribers)
    await update.message.reply_text(
        "✅ Авто-сигналы включены. Проверка каждые 15 минут. "
        "Сообщения отправляются только при BUY/SELL."
    )


async def auto_off_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    subscribers = load_subscribers()
    subscribers.discard(update.effective_chat.id)
    save_subscribers(subscribers)
    await update.message.reply_text("🔕 Авто-сигналы выключены.")


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "/signal — получить анализ\n"
        "/status — состояние бота\n"
        "/auto_on — включить авто-сигналы\n"
        "/auto_off — выключить авто-сигналы\n\n"
        "Стратегия: EMA20/50/200, RSI, MACD, ATR и пробой "
        "локальных уровней на M15 с подтверждением H1/H4."
    )


async def auto_scan(context: ContextTypes.DEFAULT_TYPE):
    global LAST_AUTO_SIGNAL_KEY
    subscribers = load_subscribers()
    if not subscribers:
        return

    try:
        result = await asyncio.to_thread(analyze_market)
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
                logger.exception("Could not send signal to chat %s", chat_id)
    except Exception:
        logger.exception("Automatic scan failed")


async def post_init(application: Application):
    application.job_queue.run_repeating(
        auto_scan,
        interval=AUTO_INTERVAL_SECONDS,
        first=60,
        name="gold_ai_auto_scan",
    )
    logger.info("GOLD AI PRO started with XAUS chart data source")


def main():
    if not BOT_TOKEN:
        raise RuntimeError("Не задан BOT_TOKEN в Environment.")

    app = (
        Application.builder()
        .token(BOT_TOKEN)
        .post_init(post_init)
        .build()
    )
    app.add_handler(CommandHandler("start", start_command))
    app.add_handler(CommandHandler("signal", signal_command))
    app.add_handler(CommandHandler("status", status_command))
    app.add_handler(CommandHandler("auto_on", auto_on_command))
    app.add_handler(CommandHandler("auto_off", auto_off_command))
    app.add_handler(CommandHandler("help", help_command))

    logger.info("Starting GOLD AI PRO polling...")
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
