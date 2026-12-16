import os
import time
import math
import asyncio
import logging
import threading
import xml.etree.ElementTree as ET

from datetime import datetime, timezone

import requests
import pandas as pd

from telegram import Update, ReplyKeyboardMarkup
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    ContextTypes,
    filters,
)

# =========================================================
# GOLD AI PRO 11.3 ELITE
# FREE RENDER / TELEGRAM / GOLD
# =========================================================

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
TWELVE_DATA_API_KEY = os.getenv(
    "TWELVE_DATA_API_KEY", ""
).strip()

SYMBOL = os.getenv("GOLD_SYMBOL", "GC=F")
SCAN_SECONDS = int(os.getenv("SCAN_SECONDS", "120"))
CACHE_SECONDS = int(os.getenv("CACHE_SECONDS", "180"))
MIN_SIGNAL_STRENGTH = int(
    os.getenv("MIN_SIGNAL_STRENGTH", "70")
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s"
)

log = logging.getLogger("GOLD_AI_PRO")

# =========================================================
# CACHE AND RATE LIMIT PROTECTION
# =========================================================

DATA_CACHE = {}
CACHE_LOCK = threading.Lock()

API_BLOCK_UNTIL = 0
API_LOCK = threading.Lock()

LAST_SIGNAL = {}
USER_TRADES = {}

# =========================================================
# TELEGRAM KEYBOARD
# =========================================================

KEYBOARD = ReplyKeyboardMarkup(
    [
        ["📊 СИГНАЛ", "🚀 ИМПУЛЬС"],
        ["📰 НОВОСТИ", "🛡 МОЯ СДЕЛКА"],
        ["ℹ️ СТАТУС"],
    ],
    resize_keyboard=True
)

# =========================================================
# HELPERS
# =========================================================

def now_utc():
    return datetime.now(timezone.utc)


def fmt_price(value):
    if value is None:
        return "—"
    return f"{float(value):.2f}"


def get_cache(key):
    with CACHE_LOCK:
        item = DATA_CACHE.get(key)

        if not item:
            return None

        if time.time() - item["time"] > CACHE_SECONDS:
            return None

        return item["data"]


def set_cache(key, data):
    with CACHE_LOCK:
        DATA_CACHE[key] = {
            "time": time.time(),
            "data": data
        }


def api_blocked():
    global API_BLOCK_UNTIL

    with API_LOCK:
        return time.time() < API_BLOCK_UNTIL


def block_api(seconds=600):
    global API_BLOCK_UNTIL

    with API_LOCK:
        API_BLOCK_UNTIL = max(
            API_BLOCK_UNTIL,
            time.time() + seconds
        )

    log.warning(
        "API BLOCKED. Retry after %s seconds",
        seconds
    )


# =========================================================
# YAHOO FINANCE SOURCE
# =========================================================

def yahoo_fetch(interval="15m", period="5d"):
    url = (
        "https://query1.finance.yahoo.com/v8/finance/chart/"
        + SYMBOL
    )

    params = {
        "interval": interval,
        "range": period,
        "includePrePost": "true"
    }

    headers = {
        "User-Agent": "Mozilla/5.0"
    }

    try:
        response = requests.get(
            url,
            params=params,
            headers=headers,
            timeout=15
        )

        response.raise_for_status()

        result = response.json()

        chart = result.get("chart", {})
        results = chart.get("result")

        if not results:
            return None

        data = results[0]

        timestamps = data.get("timestamp", [])
        quote = data["indicators"]["quote"][0]

        df = pd.DataFrame({
            "time": pd.to_datetime(
                timestamps,
                unit="s",
                utc=True
            ),
            "open": quote["open"],
            "high": quote["high"],
            "low": quote["low"],
            "close": quote["close"],
            "volume": quote["volume"]
        })

        df = df.dropna(
            subset=["open", "high", "low", "close"]
        )

        if len(df) < 60:
            return None

        df = df.sort_values("time").reset_index(drop=True)

        return df

    except Exception as e:
        log.error("Yahoo error: %s", e)
        return None


# =========================================================
# OPTIONAL TWELVE DATA SOURCE
# Only used if Yahoo fails.
# 429 protection included.
# =========================================================

def twelve_fetch(interval="15min"):
    if not TWELVE_DATA_API_KEY:
        return None

    if api_blocked():
        return None

    url = "https://api.twelvedata.com/time_series"

    params = {
        "symbol": "XAU/USD",
        "interval": interval,
        "outputsize": 200,
        "apikey": TWELVE_DATA_API_KEY
    }

    try:
        response = requests.get(
            url,
            params=params,
            timeout=15
        )

        if response.status_code == 429:
            block_api(600)
            return None

        response.raise_for_status()

        data = response.json()

        if "values" not in data:
            if "code" in data:
                log.warning("Twelve Data: %s", data)
            return None

        df = pd.DataFrame(data["values"])

        df = df.rename(columns={
            "datetime": "time"
        })

        for col in ["open", "high", "low", "close"]:
            df[col] = pd.to_numeric(
                df[col],
                errors="coerce"
            )

        df["time"] = pd.to_datetime(
            df["time"],
            utc=True
        )

        df = df.dropna()

        df = df.sort_values("time").reset_index(drop=True)

        if len(df) < 60:
            return None

        return df

    except Exception as e:
        log.error("Twelve Data error: %s", e)

        if "429" in str(e):
            block_api(600)

        return None


# =========================================================
# SHARED DATA CACHE
# =========================================================

def load_market(interval="15m", period="5d"):
    key = f"{SYMBOL}_{interval}_{period}"

    cached = get_cache(key)

    if cached is not None:
        return cached

    # Primary source
    df = yahoo_fetch(interval, period)

    # Optional backup source
    if df is None and interval == "15m":
        df = twelve_fetch("15min")

    if df is None:
        log.warning("No fresh market data")
        return None

    set_cache(key, df)

    return df


# =========================================================
# INDICATORS
# =========================================================

def calculate_indicators(df):

    df = df.copy()

    df["EMA20"] = df["close"].ewm(
        span=20,
        adjust=False
    ).mean()

    df["EMA50"] = df["close"].ewm(
        span=50,
        adjust=False
    ).mean()

    df["EMA200"] = df["close"].ewm(
        span=200,
        adjust=False
    ).mean()

    delta = df["close"].diff()

    gain = delta.clip(lower=0)
    loss = -delta.clip(upper=0)

    avg_gain = gain.ewm(
        alpha=1/14,
        adjust=False
    ).mean()

    avg_loss = loss.ewm(
        alpha=1/14,
        adjust=False
    ).mean()

    rs = avg_gain / avg_loss.replace(0, 1e-10)

    df["RSI"] = 100 - (100 / (1 + rs))

    ema12 = df["close"].ewm(
        span=12,
        adjust=False
    ).mean()

    ema26 = df["close"].ewm(
        span=26,
        adjust=False
    ).mean()

    df["MACD"] = ema12 - ema26

    df["MACD_SIGNAL"] = df["MACD"].ewm(
        span=9,
        adjust=False
    ).mean()

    prev_close = df["close"].shift(1)

    tr1 = df["high"] - df["low"]

    tr2 = (df["high"] - prev_close).abs()

    tr3 = (df["low"] - prev_close).abs()

    df["TR"] = pd.concat(
        [tr1, tr2, tr3],
        axis=1
    ).max(axis=1)

    df["ATR"] = df["TR"].ewm(
        span=14,
        adjust=False
    ).mean()

    return df


# =========================================================
# DATA FRESHNESS
# =========================================================

def data_fresh(df):

    if df is None or len(df) < 60:
        return False

    last_time = df["time"].iloc[-1]

    if last_time.tzinfo is None:
        last_time = last_time.tz_localize("UTC")

    age = (
        now_utc() - last_time
    ).total_seconds()

    # Market candle must not be older than 3 hours
    if age > 10800:
        log.warning(
            "Stale candle: %.1f minutes",
            age / 60
        )
        return False

    price = float(df["close"].iloc[-1])

    if price <= 0:
        return False

    return True


# =========================================================
# SIGNAL ENGINE
# =========================================================

def analyze_market():

    df15 = load_market("15m", "5d")
    df1h = load_market("1h", "1mo")

    if df15 is None or df1h is None:
        return {
            "signal": "WAIT",
            "reason": "Нет свежих данных рынка"
        }

    if not data_fresh(df15) or not data_fresh(df1h):
        return {
            "signal": "WAIT",
            "reason": "Котировки устарели"
        }

    df15 = calculate_indicators(df15)
    df1h = calculate_indicators(df1h)

    a = df15.iloc[-1]
    b = df1h.iloc[-1]

    price = float(a["close"])
    atr = float(a["ATR"])

    if atr <= 0:
        return {
            "signal": "WAIT",
            "reason": "ATR недоступен"
        }

    score_buy = 0
    score_sell = 0

    # EMA 15m
    if a["EMA20"] > a["EMA50"]:
        score_buy += 15
    else:
        score_sell += 15

    if a["EMA50"] > a["EMA200"]:
        score_buy += 15
    else:
        score_sell += 15

    # EMA 1h
    if b["EMA20"] > b["EMA50"]:
        score_buy += 15
    else:
        score_sell += 15

    if b["EMA50"] > b["EMA200"]:
        score_buy += 15
    else:
        score_sell += 15

    # RSI
    rsi = float(a["RSI"])

    if 50 <= rsi <= 68:
        score_buy += 10

    elif 32 <= rsi < 50:
        score_sell += 10

    # MACD
    if a["MACD"] > a["MACD_SIGNAL"]:
        score_buy += 15
    else:
        score_sell += 15

    # Momentum
    if df15["close"].iloc[-1] > df15["close"].iloc[-4]:
        score_buy += 10
    else:
        score_sell += 10

    strength = max(score_buy, score_sell)

    if score_buy > score_sell:
        direction = "BUY"

    elif score_sell > score_buy:
        direction = "SELL"

    else:
        direction = "WAIT"

    # Higher timeframe confirmation
    if direction == "BUY":
        if b["EMA20"] < b["EMA50"]:
            direction = "WAIT"

    if direction == "SELL":
        if b["EMA20"] > b["EMA50"]:
            direction = "WAIT"

    if strength < MIN_SIGNAL_STRENGTH:
        direction = "WAIT"

    # Volatility filter
    if atr / price > 0.015:
        direction = "WAIT"

    entry = price

    if direction == "BUY":
        sl = entry - atr * 1.5
        tp1 = entry + atr * 1.0
        tp2 = entry + atr * 2.0
        tp3 = entry + atr * 3.0

    elif direction == "SELL":
        sl = entry + atr * 1.5
        tp1 = entry - atr * 1.0
        tp2 = entry - atr * 2.0
        tp3 = entry - atr * 3.0

    else:
        sl = tp1 = tp2 = tp3 = None

    return {
        "signal": direction,
        "price": price,
        "entry": entry,
        "sl": sl,
        "tp1": tp1,
        "tp2": tp2,
        "tp3": tp3,
        "rsi": rsi,
        "atr": atr,
        "strength": strength,
        "buy_score": score_buy,
        "sell_score": score_sell,
        "time": a["time"],
        "reason": "Технический анализ M15/H1"
    }


# =========================================================
# SIGNAL MESSAGE
# =========================================================

def signal_message(data):

    signal = data.get("signal", "WAIT")

    if signal == "BUY":
        title = "🟢 BUY — ПОКУПКА"

    elif signal == "SELL":
        title = "🔴 SELL — ПРОДАЖА"

    else:
        title = "🟡 WAIT — ОЖИДАНИЕ"

    if signal == "WAIT":
        return (
            "🥇 GOLD AI PRO 11.3 ELITE\n"
            "━━━━━━━━━━━━━━━━━━\n"
            f"{title}\n"
            "━━━━━━━━━━━━━━━━━━\n"
            "❌ НЕТ СИГНАЛА\n"
            f"Причина: {data.get('reason')}\n"
            "━━━━━━━━━━━━━━━━━━\n"
            "Старые котировки запрещены."
        )

    return (
        "🥇 GOLD AI PRO 11.3 ELITE\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"{title}\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"💰 Цена: {fmt_price(data['price'])}\n"
        f"🎯 Сила сигнала: {data['strength']}/100\n"
        f"📊 RSI: {data['rsi']:.1f}\n"
        f"📈 ATR: {fmt_price(data['atr'])}\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"🎯 ENTRY: {fmt_price(data['entry'])}\n"
        f"🛑 SL: {fmt_price(data['sl'])}\n"
        f"✅ TP1: {fmt_price(data['tp1'])}\n"
        f"✅ TP2: {fmt_price(data['tp2'])}\n"
        f"✅ TP3: {fmt_price(data['tp3'])}\n"
        "━━━━━━━━━━━━━━━━━━\n"
        "⏱ Таймфреймы: M15 / H1\n"
        "⚠️ Сигнал не гарантирует прибыль."
    )


# =========================================================
# IMPULSE
# =========================================================

def impulse_message(data):

    if data.get("signal") == "WAIT":
        return (
            "🚀 GOLD AI PRO — ИМПУЛЬС\n"
            "━━━━━━━━━━━━━━━━━━\n"
            "🟡 НЕТ ПОДТВЕРЖДЁННОГО ИМПУЛЬСА\n"
            f"Причина: {data.get('reason')}\n"
            "━━━━━━━━━━━━━━━━━━\n"
            "Ждём свежие данные."
        )

    direction = data["signal"]

    if direction == "BUY":
        move = "⬆️ ВВЕРХ"

    else:
        move = "⬇️ ВНИЗ"

    return (
        "🚀 GOLD AI PRO — ИМПУЛЬС\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"📍 Направление: {move}\n"
        f"💰 Цена: {fmt_price(data['price'])}\n"
        f"💪 Сила: {data['strength']}/100\n"
        f"📊 RSI: {data['rsi']:.1f}\n"
        f"📈 ATR: {fmt_price(data['atr'])}\n"
        "━━━━━━━━━━━━━━━━━━\n"
        "⚠️ Импульс не означает гарантированное движение."
    )


# =========================================================
# NEWS RSS
# =========================================================

def get_news():

    urls = [
        "https://feeds.finance.yahoo.com/rss/2.0/headline"
        "?s=GC=F&region=US&lang=en-US",

        "https://www.investing.com/rss/news_25.rss",
    ]

    news = []

    for url in urls:

        try:
            response = requests.get(
                url,
                headers={"User-Agent": "Mozilla/5.0"},
                timeout=12
            )

            response.raise_for_status()

            root = ET.fromstring(response.content)

            for item in root.findall(".//item")[:10]:

                title = item.findtext("title")

                if title:
                    news.append(title.strip())

        except Exception as e:
            log.warning("RSS error: %s", e)

    news = list(dict.fromkeys(news))

    return news[:10]


def news_message():

    news = get_news()

    if not news:
        return (
            "📰 GOLD AI PRO — НОВОСТИ\n"
            "━━━━━━━━━━━━━━━━━━\n"
            "Нет доступных новостей.\n"
            "━━━━━━━━━━━━━━━━━━\n"
            "Проверь позже."
        )

    text = (
        "📰 GOLD AI PRO — НОВОСТИ\n"
        "━━━━━━━━━━━━━━━━━━\n"
    )

    for i, title in enumerate(news, 1):
        text += f"{i}. {title}\n\n"

    text += (
        "━━━━━━━━━━━━━━━━━━\n"
        "⚠️ Заголовки не являются торговым сигналом.\n"
        "Бот не гарантирует направление рынка."
    )

    return text


# =========================================================
# MY TRADE
# =========================================================

def trade_message(user_id):

    trade = USER_TRADES.get(user_id)

    if not trade:
        return (
            "🛡 GOLD AI PRO — МОЯ СДЕЛКА\n"
            "━━━━━━━━━━━━━━━━━━\n"
            "📭 Нет открытой виртуальной сделки.\n"
            "━━━━━━━━━━━━━━━━━━\n"
            "Для фиксации сигнала нажми СИГНАЛ."
        )

    return (
        "🛡 GOLD AI PRO — МОЯ СДЕЛКА\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"📍 Направление: {trade['signal']}\n"
        f"💰 Entry: {fmt_price(trade['entry'])}\n"
        f"🛑 SL: {fmt_price(trade['sl'])}\n"
        f"🎯 TP1: {fmt_price(trade['tp1'])}\n"
        f"🎯 TP2: {fmt_price(trade['tp2'])}\n"
        f"🎯 TP3: {fmt_price(trade['tp3'])}\n"
        "━━━━━━━━━━━━━━━━━━\n"
        "Виртуальная сделка. Не реальный ордер."
    )


# =========================================================
# STATUS
# =========================================================

def status_message():

    blocked = api_blocked()

    df = get_cache(f"{SYMBOL}_15m_5d")

    if df is None:
        data_status = "❌ Нет свежего кеша"

    else:
        data_status = "✅ Данные загружены"

    if blocked:
        api_status = "⏸ Twelve Data на паузе после 429"

    else:
        api_status = "✅ Twelve Data доступен"

    return (
        "ℹ️ GOLD AI PRO 11.3 ELITE\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"📡 Источник: Yahoo Finance\n"
        f"📊 Символ: {SYMBOL}\n"
        f"📈 Котировки: {data_status}\n"
        f"🔑 Резерв API: {api_status}\n"
        f"⏱ Интервал: {SCAN_SECONDS} сек.\n"
        f"🧠 Кеш: {CACHE_SECONDS} сек.\n"
        "━━━━━━━━━━━━━━━━━━\n"
        "Старые сигналы запрещены."
    )


# =========================================================
# TELEGRAM HANDLERS
# =========================================================

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):

    await update.message.reply_text(
        "🥇 GOLD AI PRO 11.3 ELITE\n"
        "━━━━━━━━━━━━━━━━━━\n"
        "📊 Анализ золота\n"
        "🚀 Импульсы\n"
        "📰 Новости\n"
        "🛡 Моя сделка\n"
        "ℹ️ Статус\n"
        "━━━━━━━━━━━━━━━━━━\n"
        "Выбери кнопку ниже.",
        reply_markup=KEYBOARD
    )


async def signal_handler(update, context):

    await update.message.reply_text(
        "🔎 ПРОВЕРЯЮ РЫНОК..."
    )

    data = await asyncio.to_thread(
        analyze_market
    )

    await update.message.reply_text(
        signal_message(data),
        reply_markup=KEYBOARD
    )


async def impulse_handler(update, context):

    await update.message.reply_text(
        "🚀 ПРОВЕРЯЮ ИМПУЛЬС..."
    )

    data = await asyncio.to_thread(
        analyze_market
    )

    await update.message.reply_text(
        impulse_message(data),
        reply_markup=KEYBOARD
    )


async def news_handler(update, context):

    await update.message.reply_text(
        "📰 ЧИТАЮ НОВОСТИ..."
    )

    news = await asyncio.to_thread(
        news_message
    )

    await update.message.reply_text(
        news,
        reply_markup=KEYBOARD
    )


async def my_trade_handler(update, context):

    user_id = update.effective_user.id

    await update.message.reply_text(
        trade_message(user_id),
        reply_markup=KEYBOARD
    )


async def status_handler(update, context):

    await update.message.reply_text(
        status_message(),
        reply_markup=KEYBOARD
    )


async def text_handler(update, context):

    text = update.message.text.strip().upper()

    if "СИГНАЛ" in text:
        await signal_handler(update, context)

    elif "ИМПУЛЬС" in text:
        await impulse_handler(update, context)

    elif "НОВОСТИ" in text:
        await news_handler(update, context)

    elif "МОЯ СДЕЛКА" in text:
        await my_trade_handler(update, context)

    elif "СТАТУС" in text:
        await status_handler(update, context)

    else:
        await update.message.reply_text(
            "Выбери кнопку меню.",
            reply_markup=KEYBOARD
        )


# =========================================================
# AUTOMATIC MARKET MONITOR
# =========================================================

async def auto_scan(context):

    try:
        data = await asyncio.to_thread(
            analyze_market
        )

        if data.get("signal") in ["BUY", "SELL"]:

            signal = data["signal"]

            key = (
                f"{signal}_"
                f"{round(data['price'], 1)}"
            )

            if LAST_SIGNAL.get("key") != key:

                LAST_SIGNAL["key"] = key

                for user_id in context.application.bot_data.get(
                    "users", []
                ):

                    try:
                        await context.bot.send_message(
                            chat_id=user_id,
                            text=signal_message(data)
                        )

                    except Exception as e:
                        log.warning(
                            "Send signal error: %s",
                            e
                        )

    except Exception as e:
        log.error("Auto scan error: %s", e)


async def post_init(application):

    application.bot_data["users"] = []

    log.info("GOLD AI PRO 11.3 ELITE started")


# =========================================================
# MAIN
# =========================================================

def main():

    if not BOT_TOKEN:
        raise RuntimeError(
            "BOT_TOKEN is missing in Render Environment"
        )

    app = (
        Application.builder()
        .token(BOT_TOKEN)
        .post_init(post_init)
        .build()
    )

    app.add_handler(
        CommandHandler("start", start)
    )

    app.add_handler(
        MessageHandler(
            filters.TEXT & ~filters.COMMAND,
            text_handler
        )
    )

    log.info(
        "GOLD AI PRO 11.3 ELITE STARTED"
    )

    app.run_polling(
        drop_pending_updates=True
    )


if __name__ == "__main__":
    main()
