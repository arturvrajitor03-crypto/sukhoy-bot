
# ============================================================
# GOLD AI PRO 11.3 ELITE
# ALL IN ONE - RENDER FREE
# Yahoo Finance / Telegram / M15 / H1 / H4
#
# Render Build Command:
# pip install python-telegram-bot[job-queue]==21.10 pandas==2.2.3 requests==2.32.3
#
# Render Start Command:
# python main.py
# ============================================================

import os
import time
import json
import logging
import asyncio
import threading
import xml.etree.ElementTree as ET

from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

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

# ============================================================
# SETTINGS
# ============================================================

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()

SYMBOL = os.getenv("GOLD_SYMBOL", "GC=F")

SCAN_SECONDS = int(os.getenv("SCAN_SECONDS", "120"))

CACHE_SECONDS = int(os.getenv("CACHE_SECONDS", "120"))

MIN_SIGNAL_STRENGTH = int(
    os.getenv("MIN_SIGNAL_STRENGTH", "70")
)

SIGNAL_COOLDOWN = int(
    os.getenv("SIGNAL_COOLDOWN", "1800")
)

PORT = int(os.getenv("PORT", "10000"))

STATE_FILE = "gold_ai_state.json"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s"
)

log = logging.getLogger("GOLD_AI_PRO")

# ============================================================
# GLOBAL STATE
# ============================================================

CACHE = {}
CACHE_LOCK = threading.Lock()

DATA_LOCK = threading.Lock()

SUBSCRIBERS = set()

USER_TRADES = {}

LAST_AUTO_SIGNAL = {}

LAST_AUTO_TIME = 0

LAST_DATA_ERROR = ""

# ============================================================
# TELEGRAM KEYBOARD
# ============================================================

KEYBOARD = ReplyKeyboardMarkup(
    [
        ["📊 СИГНАЛ", "🚀 ИМПУЛЬС"],
        ["📰 НОВОСТИ", "🛡 МОЯ СДЕЛКА"],
        ["ℹ️ СТАТУС"],
    ],
    resize_keyboard=True
)

# ============================================================
# STATE SAVE / LOAD
# ============================================================

def load_state():

    global SUBSCRIBERS, USER_TRADES

    try:
        if os.path.exists(STATE_FILE):

            with open(STATE_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)

            SUBSCRIBERS = set(
                str(x) for x in data.get("subscribers", [])
            )

            USER_TRADES = data.get("trades", {})

            log.info("State loaded")

    except Exception as e:
        log.error("State load error: %s", e)


def save_state():

    try:
        with DATA_LOCK:

            data = {
                "subscribers": list(SUBSCRIBERS),
                "trades": USER_TRADES
            }

            temp_file = STATE_FILE + ".tmp"

            with open(temp_file, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False)

            os.replace(temp_file, STATE_FILE)

    except Exception as e:
        log.error("State save error: %s", e)


# ============================================================
# CACHE
# ============================================================

def cache_get(key):

    with CACHE_LOCK:

        item = CACHE.get(key)

        if not item:
            return None

        if time.time() - item["time"] > CACHE_SECONDS:
            return None

        return item["data"]


def cache_set(key, data):

    with CACHE_LOCK:

        CACHE[key] = {
            "time": time.time(),
            "data": data
        }


# ============================================================
# TIME / FORMAT
# ============================================================

def utc_now():
    return datetime.now(timezone.utc)


def fmt(value):

    if value is None:
        return "—"

    return f"{float(value):.2f}"


def candle_age(df):

    last_time = df["time"].iloc[-1]

    if last_time.tzinfo is None:
        last_time = last_time.tz_localize("UTC")

    return (
        utc_now() - last_time
    ).total_seconds()


# ============================================================
# YAHOO FINANCE
# ============================================================

def yahoo_fetch(interval, period):

    global LAST_DATA_ERROR

    urls = [
        "https://query1.finance.yahoo.com/v8/finance/chart/",
        "https://query2.finance.yahoo.com/v8/finance/chart/"
    ]

    params = {
        "interval": interval,
        "range": period,
        "includePrePost": "true"
    }

    headers = {
        "User-Agent": "Mozilla/5.0"
    }

    for base_url in urls:

        try:

            response = requests.get(
                base_url + SYMBOL,
                params=params,
                headers=headers,
                timeout=15
            )

            response.raise_for_status()

            result = response.json()

            chart = result.get("chart", {})
            results = chart.get("result")

            if not results:
                continue

            item = results[0]

            timestamps = item.get("timestamp", [])

            quote = item["indicators"]["quote"][0]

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
                "volume": quote.get("volume", [0] * len(timestamps))
            })

            df = df.dropna(
                subset=["open", "high", "low", "close"]
            )

            df = df.sort_values("time")
            df = df.reset_index(drop=True)

            if len(df) < 60:
                continue

            LAST_DATA_ERROR = ""

            return df

        except Exception as e:

            LAST_DATA_ERROR = str(e)

            log.warning(
                "Yahoo source error: %s",
                e
            )

    return None


# ============================================================
# SHARED MARKET DATA
# ============================================================

def load_market(interval, period):

    key = f"{SYMBOL}_{interval}_{period}"

    cached = cache_get(key)

    if cached is not None:
        return cached

    df = yahoo_fetch(interval, period)

    if df is None:
        return None

    cache_set(key, df)

    return df


# ============================================================
# INDICATORS
# ============================================================

def calculate_indicators(df):

    df = df.copy()

    close = df["close"]

    df["EMA20"] = close.ewm(
        span=20,
        adjust=False
    ).mean()

    df["EMA50"] = close.ewm(
        span=50,
        adjust=False
    ).mean()

    df["EMA200"] = close.ewm(
        span=200,
        adjust=False
    ).mean()

    delta = close.diff()

    gain = delta.clip(lower=0)

    loss = -delta.clip(upper=0)

    avg_gain = gain.ewm(
        alpha=1 / 14,
        adjust=False
    ).mean()

    avg_loss = loss.ewm(
        alpha=1 / 14,
        adjust=False
    ).mean()

    rs = avg_gain / avg_loss.replace(0, 1e-10)

    df["RSI"] = 100 - (100 / (1 + rs))

    ema12 = close.ewm(
        span=12,
        adjust=False
    ).mean()

    ema26 = close.ewm(
        span=26,
        adjust=False
    ).mean()

    df["MACD"] = ema12 - ema26

    df["MACD_SIGNAL"] = df["MACD"].ewm(
        span=9,
        adjust=False
    ).mean()

    previous = close.shift(1)

    tr = pd.concat(
        [
            df["high"] - df["low"],
            (df["high"] - previous).abs(),
            (df["low"] - previous).abs()
        ],
        axis=1
    ).max(axis=1)

    df["ATR"] = tr.ewm(
        span=14,
        adjust=False
    ).mean()

    return df


# ============================================================
# DATA VALIDATION
# ============================================================

def validate_data(df, timeframe):

    if df is None or len(df) < 60:
        return False

    age = candle_age(df)

    if timeframe == "15m":
        max_age = 3 * 60 * 60

    elif timeframe == "1h":
        max_age = 5 * 60 * 60

    else:
        max_age = 8 * 60 * 60

    if age < -300 or age > max_age:

        log.warning(
            "Stale data %s: %.1f minutes",
            timeframe,
            age / 60
        )

        return False

    price = float(df["close"].iloc[-1])

    return price > 0


# ============================================================
# H4 AGGREGATION
# ============================================================

def make_h4(df1h):

    if df1h is None:
        return None

    data = df1h.copy()

    data = data.set_index("time")

    result = data.resample("4h").agg({
        "open": "first",
        "high": "max",
        "low": "min",
        "close": "last",
        "volume": "sum"
    })

    result = result.dropna()

    result = result.reset_index()

    return result


# ============================================================
# MARKET ANALYSIS
# ============================================================

def analyze_market():

    df15 = load_market("15m", "5d")

    df1h = load_market("1h", "1mo")

    if df15 is None or df1h is None:

        return {
            "signal": "WAIT",
            "reason": "Источник не предоставил данные"
        }

    if not validate_data(df15, "15m"):

        return {
            "signal": "WAIT",
            "reason": "M15: котировки устарели"
        }

    if not validate_data(df1h, "1h"):

        return {
            "signal": "WAIT",
            "reason": "H1: котировки устарели"
        }

    df15 = calculate_indicators(df15)

    df1h = calculate_indicators(df1h)

    df4h = make_h4(df1h)

    if df4h is None or len(df4h) < 60:

        return {
            "signal": "WAIT",
            "reason": "Недостаточно данных H4"
        }

    df4h = calculate_indicators(df4h)

    a = df15.iloc[-1]

    b = df1h.iloc[-1]

    c = df4h.iloc[-1]

    price = float(a["close"])

    atr = float(a["ATR"])

    rsi = float(a["RSI"])

    if not all(map(
        lambda x: pd.notna(x),
        [price, atr, rsi, a["EMA200"], b["EMA200"], c["EMA200"]]
    )):

        return {
            "signal": "WAIT",
            "reason": "Индикаторы ещё рассчитываются"
        }

    if atr <= 0 or price <= 0:

        return {
            "signal": "WAIT",
            "reason": "Некорректная цена или ATR"
        }

    buy = 0

    sell = 0

    # M15 TREND

    if a["EMA20"] > a["EMA50"]:
        buy += 15
    else:
        sell += 15

    if a["EMA50"] > a["EMA200"]:
        buy += 10
    else:
        sell += 10

    # H1 TREND

    if b["EMA20"] > b["EMA50"]:
        buy += 15
    else:
        sell += 15

    if b["EMA50"] > b["EMA200"]:
        buy += 10
    else:
        sell += 10

    # H4 TREND

    if c["EMA20"] > c["EMA50"]:
        buy += 15
    else:
        sell += 15

    # RSI

    if 50 <= rsi <= 68:
        buy += 10

    elif 32 <= rsi < 50:
        sell += 10

    # MACD

    if a["MACD"] > a["MACD_SIGNAL"]:
        buy += 15
    else:
        sell += 15

    # MOMENTUM

    if df15["close"].iloc[-1] > df15["close"].iloc[-4]:
        buy += 10
    else:
        sell += 10

    strength = max(buy, sell)

    if buy > sell:
        direction = "BUY"

    elif sell > buy:
        direction = "SELL"

    else:
        direction = "WAIT"

    # H4 CONFIRMATION

    if direction == "BUY" and c["EMA20"] < c["EMA50"]:
        direction = "WAIT"

    if direction == "SELL" and c["EMA20"] > c["EMA50"]:
        direction = "WAIT"

    # SIGNAL FILTER

    if strength < MIN_SIGNAL_STRENGTH:
        direction = "WAIT"

    # EXTREME VOLATILITY FILTER

    if atr / price > 0.015:
        direction = "WAIT"

    entry = price

    sl = None
    tp1 = None
    tp2 = None
    tp3 = None

    if direction == "BUY":

        sl = entry - atr * 1.5

        tp1 = entry + atr

        tp2 = entry + atr * 2

        tp3 = entry + atr * 3

    elif direction == "SELL":

        sl = entry + atr * 1.5

        tp1 = entry - atr

        tp2 = entry - atr * 2

        tp3 = entry - atr * 3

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
        "buy": buy,
        "sell": sell,
        "time": str(a["time"]),
        "reason": "Технический анализ M15/H1/H4"
    }


# ============================================================
# SIGNAL MESSAGE
# ============================================================

def signal_message(d):

    direction = d.get("signal", "WAIT")

    if direction == "BUY":
        title = "🟢 BUY — ПОКУПКА"

    elif direction == "SELL":
        title = "🔴 SELL — ПРОДАЖА"

    else:

        return (
            "🥇 GOLD AI PRO 11.3 ELITE\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            "🟡 WAIT — ОЖИДАНИЕ\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            "❌ НЕТ НАДЁЖНОГО СИГНАЛА\n"
            f"Причина: {d.get('reason')}\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            "Сигнал по старой цене запрещён."
        )

    return (
        "🥇 GOLD AI PRO 11.3 ELITE\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"{title}\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"💰 ЦЕНА: {fmt(d['price'])}\n"
        f"🎯 СИЛА: {d['strength']}/100\n"
        f"📊 RSI: {d['rsi']:.1f}\n"
        f"📈 ATR: {fmt(d['atr'])}\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"🎯 ENTRY: {fmt(d['entry'])}\n"
        f"🛑 STOP LOSS: {fmt(d['sl'])}\n"
        f"✅ TAKE PROFIT 1: {fmt(d['tp1'])}\n"
        f"✅ TAKE PROFIT 2: {fmt(d['tp2'])}\n"
        f"✅ TAKE PROFIT 3: {fmt(d['tp3'])}\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "📊 АНАЛИЗ: M15 / H1 / H4\n"
        f"🕒 UTC: {d['time']}\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "⚠️ Не является гарантией прибыли."
    )


# ============================================================
# IMPULSE
# ============================================================

def impulse_message(d):

    if d.get("signal") == "WAIT":

        return (
            "🚀 GOLD AI PRO — ИМПУЛЬС\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            "🟡 НЕТ ПОДТВЕРЖДЁННОГО ИМПУЛЬСА\n"
            f"Причина: {d.get('reason')}\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            "ЖДЁМ НОВЫЕ ДАННЫЕ."
        )

    direction = (
        "⬆️ ВВЕРХ"
        if d["signal"] == "BUY"
        else "⬇️ ВНИЗ"
    )

    return (
        "🚀 GOLD AI PRO — ИМПУЛЬС\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"📍 НАПРАВЛЕНИЕ: {direction}\n"
        f"💰 ЦЕНА: {fmt(d['price'])}\n"
        f"💪 СИЛА: {d['strength']}/100\n"
        f"📊 RSI: {d['rsi']:.1f}\n"
        f"📈 ATR: {fmt(d['atr'])}\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "⚠️ Это оценка текущего движения,\n"
        "а не гарантия будущего импульса."
    )


# ============================================================
# NEWS
# ============================================================

def get_news():

    url = (
        "https://feeds.finance.yahoo.com/rss/2.0/headline"
        "?s=GC=F&region=US&lang=en-US"
    )

    try:

        response = requests.get(
            url,
            headers={"User-Agent": "Mozilla/5.0"},
            timeout=15
        )

        response.raise_for_status()

        root = ET.fromstring(response.content)

        news = []

        for item in root.findall(".//item")[:10]:

            title = item.findtext("title")

            if title:
                news.append(title.strip())

        return news

    except Exception as e:

        log.error("News error: %s", e)

        return []


def news_message():

    news = get_news()

    if not news:

        return (
            "📰 GOLD AI PRO — НОВОСТИ\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            "Новости временно недоступны.\n"
            "Попробуй позже."
        )

    result = (
        "📰 GOLD AI PRO — НОВОСТИ\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
    )

    for i, item in enumerate(news, 1):

        result += f"{i}. {item}\n\n"

    result += (
        "━━━━━━━━━━━━━━━━━━━━\n"
        "⚠️ Заголовки не являются торговым сигналом."
    )

    return result


# ============================================================
# MY TRADE
# ============================================================

def trade_message(user_id):

    trade = USER_TRADES.get(str(user_id))

    if not trade:

        return (
            "🛡 GOLD AI PRO — МОЯ СДЕЛКА\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            "📭 НЕТ СОХРАНЁННОЙ СДЕЛКИ\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            "Сначала получи сигнал BUY или SELL."
        )

    return (
        "🛡 GOLD AI PRO — МОЯ СДЕЛКА\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"📍 {trade['signal']}\n"
        f"💰 ENTRY: {fmt(trade['entry'])}\n"
        f"🛑 SL: {fmt(trade['sl'])}\n"
        f"🎯 TP1: {fmt(trade['tp1'])}\n"
        f"🎯 TP2: {fmt(trade['tp2'])}\n"
        f"🎯 TP3: {fmt(trade['tp3'])}\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "Сохранённый расчёт, не реальный ордер."
    )


# ============================================================
# STATUS
# ============================================================

def status_message():

    cached = cache_get(f"{SYMBOL}_15m_5d")

    if cached is None:
        data_status = "❌ НЕТ СВЕЖЕГО КЕША"
    else:
        data_status = "✅ КЕШ ДОСТУПЕН"

    return (
        "ℹ️ GOLD AI PRO 11.3 ELITE\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"📡 ИСТОЧНИК: Yahoo Finance\n"
        f"📊 SYMBOL: {SYMBOL}\n"
        f"📈 ДАННЫЕ: {data_status}\n"
        f"⏱ SCAN: {SCAN_SECONDS} сек.\n"
        f"🧠 CACHE: {CACHE_SECONDS} сек.\n"
        f"👥 ПОДПИСЧИКИ: {len(SUBSCRIBERS)}\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"Последняя ошибка: {LAST_DATA_ERROR or 'нет'}"
    )


# ============================================================
# TELEGRAM COMMANDS
# ============================================================

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):

    user_id = str(update.effective_user.id)

    SUBSCRIBERS.add(user_id)

    save_state()

    await update.message.reply_text(
        "🥇 GOLD AI PRO 11.3 ELITE\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "✅ АВТОМОНИТОРИНГ ВКЛЮЧЁН\n"
        "📊 Анализ золота\n"
        "🚀 Импульсы\n"
        "📰 Новости\n"
        "🛡 Моя сделка\n"
        "ℹ️ Статус\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "ВЫБЕРИ КНОПКУ НИЖЕ.",
        reply_markup=KEYBOARD
    )


async def signal_handler(update, context):

    await update.message.reply_text(
        "🔎 ПРОВЕРЯЮ РЫНОК..."
    )

    d = await asyncio.to_thread(analyze_market)

    if d.get("signal") in ("BUY", "SELL"):

        USER_TRADES[str(update.effective_user.id)] = d

        save_state()

    await update.message.reply_text(
        signal_message(d),
        reply_markup=KEYBOARD
    )


async def impulse_handler(update, context):

    await update.message.reply_text(
        "🚀 ПРОВЕРЯЮ ИМПУЛЬС..."
    )

    d = await asyncio.to_thread(analyze_market)

    await update.message.reply_text(
        impulse_message(d),
        reply_markup=KEYBOARD
    )


async def news_handler(update, context):

    await update.message.reply_text(
        "📰 ЧИТАЮ НОВОСТИ..."
    )

    result = await asyncio.to_thread(news_message)

    await update.message.reply_text(
        result,
        reply_markup=KEYBOARD
    )


async def trade_handler(update, context):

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


async def stop_handler(update, context):

    user_id = str(update.effective_user.id)

    SUBSCRIBERS.discard(user_id)

    save_state()

    await update.message.reply_text(
        "🔕 Автоматические сигналы отключены.\n"
        "Нажми /start, чтобы включить снова.",
        reply_markup=KEYBOARD
    )


# ============================================================
# TEXT HANDLER
# ============================================================

async def text_handler(update, context):

    text = update.message.text.strip().upper()

    if "СИГНАЛ" in text:

        await signal_handler(update, context)

    elif "ИМПУЛЬС" in text:

        await impulse_handler(update, context)

    elif "НОВОСТИ" in text:

        await news_handler(update, context)

    elif "МОЯ СДЕЛКА" in text:

        await trade_handler(update, context)

    elif "СТАТУС" in text:

        await status_handler(update, context)

    else:

        await update.message.reply_text(
            "Выбери кнопку меню.",
            reply_markup=KEYBOARD
        )


# ============================================================
# AUTOMATIC SIGNAL SCANNER
# ============================================================

async def auto_scan(context):

    global LAST_AUTO_SIGNAL, LAST_AUTO_TIME

    try:

        d = await asyncio.to_thread(analyze_market)

        direction = d.get("signal")

        if direction not in ("BUY", "SELL"):
            return

        now = time.time()

        price = d["price"]

        key = direction

        previous = LAST_AUTO_SIGNAL.get(key)

        if previous is not None:

            same_direction = previous["direction"] == direction

            similar_price = (
                abs(previous["price"] - price)
                < max(d["atr"] * 0.5, 0.01)
            )

            if (
                same_direction
                and similar_price
                and now - LAST_AUTO_TIME < SIGNAL_COOLDOWN
            ):
                return

        if now - LAST_AUTO_TIME < SIGNAL_COOLDOWN:
            return

        LAST_AUTO_SIGNAL[key] = {
            "direction": direction,
            "price": price
        }

        LAST_AUTO_TIME = now

        save_state()

        subscribers = list(SUBSCRIBERS)

        for user_id in subscribers:

            try:

                await context.bot.send_message(
                    chat_id=int(user_id),
                    text=signal_message(d)
                )

            except Exception as e:

                log.warning(
                    "Telegram send error: %s",
                    e
                )

    except Exception as e:

        log.error("Auto scanner error: %s", e)


# ============================================================
# APPLICATION START
# ============================================================

async def post_init(application):

    load_state()

    application.job_queue.run_repeating(
        auto_scan,
        interval=SCAN_SECONDS,
        first=30
    )

    log.info(
        "GOLD AI PRO 11.3 ELITE AUTO SCANNER STARTED"
    )


# ============================================================
# RENDER HEALTH SERVER
# ============================================================

class HealthHandler(BaseHTTPRequestHandler):

    def do_GET(self):

        if self.path == "/health" or self.path == "/":

            body = b"GOLD AI PRO 11.3 ELITE OK"

            self.send_response(200)

            self.send_header(
                "Content-Type",
                "text/plain"
            )

            self.send_header(
                "Content-Length",
                str(len(body))
            )

            self.end_headers()

            self.wfile.write(body)

        else:

            self.send_response(404)

            self.end_headers()

    def log_message(self, format, *args):
        return


def start_health_server():

    server = ThreadingHTTPServer(
        ("0.0.0.0", PORT),
        HealthHandler
    )

    thread = threading.Thread(
        target=server.serve_forever,
        daemon=True
    )

    thread.start()

    log.info("Health server started on port %s", PORT)


# ============================================================
# MAIN
# ============================================================

def main():

    if not BOT_TOKEN:

        raise RuntimeError(
            "BOT_TOKEN is missing. Add it in Render Environment."
        )

    start_health_server()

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
        CommandHandler("stop", stop_handler)
    )

    app.add_handler(
        MessageHandler(
            filters.TEXT & ~filters.COMMAND,
            text_handler
        )
    )

    log.info("GOLD AI PRO 11.3 ELITE STARTING")

    app.run_polling(
        drop_pending_updates=True
    )


if __name__ == "__main__":
    main()
