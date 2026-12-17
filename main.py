
import os
import time
import logging
import threading
import requests
import pandas as pd
import xml.etree.ElementTree as ET

from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer

from telegram import Update, ReplyKeyboardMarkup
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    ContextTypes,
    filters,
)

# =========================================================
# GOLD AI PRO 15.0 ELITE
# FREE BYBIT MARKET DATA + TELEGRAM
# =========================================================

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()

BYBIT_URL = "https://api.bybit.com"

SYMBOL = os.getenv("SYMBOL", "XAUUSDT").strip().upper()
CATEGORY = os.getenv("CATEGORY", "linear").strip()

SCAN_SECONDS = 300
MIN_SIGNAL_SCORE = 5

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s"
)

logger = logging.getLogger("GOLD_AI_PRO")

session = requests.Session()

session.headers.update({
    "User-Agent": "GOLD-AI-PRO/15.0"
})

last_signal = None
last_signal_time = 0


# =========================================================
# RENDER WEB SERVER
# =========================================================

class HealthHandler(BaseHTTPRequestHandler):

    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/plain")
        self.end_headers()
        self.wfile.write(b"GOLD AI PRO 15.0 ONLINE")

    def log_message(self, *args):
        pass


def start_web_server():

    port = int(os.getenv("PORT", "10000"))

    server = HTTPServer(
        ("0.0.0.0", port),
        HealthHandler
    )

    server.serve_forever()


threading.Thread(
    target=start_web_server,
    daemon=True
).start()


# =========================================================
# HTTP REQUEST
# =========================================================

def api_get(path, params):

    url = BYBIT_URL + path

    response = session.get(
        url,
        params=params,
        timeout=15
    )

    response.raise_for_status()

    data = response.json()

    if data.get("retCode") != 0:
        raise Exception(
            "BYBIT ERROR: " + str(data.get("retMsg"))
        )

    return data["result"]


# =========================================================
# GET CANDLES
# =========================================================

def get_candles(interval="5", limit=200):

    result = api_get(
        "/v5/market/kline",
        {
            "category": CATEGORY,
            "symbol": SYMBOL,
            "interval": interval,
            "limit": limit
        }
    )

    rows = result.get("list", [])

    if len(rows) < 50:
        raise Exception("Мало свечей")

    df = pd.DataFrame(
        rows,
        columns=[
            "time",
            "open",
            "high",
            "low",
            "close",
            "volume",
            "turnover"
        ]
    )

    df = df.iloc[::-1].copy()

    for column in [
        "open", "high", "low", "close", "volume"
    ]:
        df[column] = pd.to_numeric(
            df[column],
            errors="coerce"
        )

    df["time"] = pd.to_numeric(
        df["time"],
        errors="coerce"
    )

    df.dropna(inplace=True)

    return df.reset_index(drop=True)


# =========================================================
# REAL-TIME PRICE
# =========================================================

def get_price():

    result = api_get(
        "/v5/market/tickers",
        {
            "category": CATEGORY,
            "symbol": SYMBOL
        }
    )

    tickers = result.get("list", [])

    if not tickers:
        raise Exception("Нет цены")

    price = float(tickers[0]["lastPrice"])

    if price <= 0:
        raise Exception("Неверная цена")

    return price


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

    high_low = df["high"] - df["low"]

    high_close = (
        df["high"] - df["close"].shift()
    ).abs()

    low_close = (
        df["low"] - df["close"].shift()
    ).abs()

    tr = pd.concat(
        [
            high_low,
            high_close,
            low_close
        ],
        axis=1
    ).max(axis=1)

    df["ATR"] = tr.ewm(
        alpha=1/14,
        adjust=False
    ).mean()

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

    return df


# =========================================================
# MARKET ANALYSIS
# =========================================================

def analyze_market():

    price = get_price()

    m5 = calculate_indicators(
        get_candles("5")
    )

    m15 = calculate_indicators(
        get_candles("15")
    )

    h1 = calculate_indicators(
        get_candles("60")
    )

    h4 = calculate_indicators(
        get_candles("240")
    )

    a = m5.iloc[-2]
    b = m15.iloc[-2]
    c = h1.iloc[-2]
    d = h4.iloc[-2]

    score = 0

    # TREND M15
    if b["EMA20"] > b["EMA50"]:
        score += 1

    if b["EMA20"] < b["EMA50"]:
        score -= 1

    # TREND H1
    if c["EMA20"] > c["EMA50"]:
        score += 2

    if c["EMA20"] < c["EMA50"]:
        score -= 2

    # TREND H4
    if d["EMA20"] > d["EMA50"]:
        score += 2

    if d["EMA20"] < d["EMA50"]:
        score -= 2

    # RSI M15
    if 50 < b["RSI"] < 70:
        score += 1

    if 30 < b["RSI"] < 50:
        score -= 1

    # MACD M15
    if b["MACD"] > b["MACD_SIGNAL"]:
        score += 1

    if b["MACD"] < b["MACD_SIGNAL"]:
        score -= 1

    # M5 CONFIRMATION
    if a["close"] > a["EMA20"]:
        score += 1

    if a["close"] < a["EMA20"]:
        score -= 1

    atr = float(b["ATR"])

    if atr <= 0:
        raise Exception("ATR ошибка")

    if score >= MIN_SIGNAL_SCORE:

        direction = "BUY"

    elif score <= -MIN_SIGNAL_SCORE:

        direction = "SELL"

    else:

        direction = "WAIT"

    if direction == "BUY":

        entry = price

        sl = entry - atr * 1.5

        tp1 = entry + atr * 1.0

        tp2 = entry + atr * 2.0

        tp3 = entry + atr * 3.0

    elif direction == "SELL":

        entry = price

        sl = entry + atr * 1.5

        tp1 = entry - atr * 1.0

        tp2 = entry - atr * 2.0

        tp3 = entry - atr * 3.0

    else:

        entry = price

        sl = 0

        tp1 = 0

        tp2 = 0

        tp3 = 0

    return {
        "price": price,
        "direction": direction,
        "score": score,
        "atr": atr,
        "rsi": float(b["RSI"]),
        "entry": entry,
        "sl": sl,
        "tp1": tp1,
        "tp2": tp2,
        "tp3": tp3,
        "trend_h1": (
            "UP" if c["EMA20"] > c["EMA50"]
            else "DOWN"
        ),
        "trend_h4": (
            "UP" if d["EMA20"] > d["EMA50"]
            else "DOWN"
        )
    }


# =========================================================
# SIGNAL CARD
# =========================================================

def signal_text():

    data = analyze_market()

    direction = data["direction"]

    if direction == "BUY":

        emoji = "🟢"

    elif direction == "SELL":

        emoji = "🔴"

    else:

        emoji = "🟡"

    now = datetime.now(
        timezone.utc
    ).strftime("%H:%M:%S UTC")

    text = (
        "🥇 GOLD AI PRO 15.0 ELITE\n"
        "━━━━━━━━━━━━━━━━━━\n"
        "📊 BYBIT MARKET ANALYSIS\n"
        "Symbol: " + SYMBOL + "\n"
        "Category: " + CATEGORY + "\n"
        "━━━━━━━━━━━━━━━━━━\n"
        + emoji + " SIGNAL: " + direction + "\n"
        "💰 PRICE: " + str(round(data["price"], 3)) + "\n"
        "📈 SCORE: " + str(data["score"]) + "\n"
        "📉 RSI M15: " + str(round(data["rsi"], 2)) + "\n"
        "🕐 H1 TREND: " + data["trend_h1"] + "\n"
        "🕓 H4 TREND: " + data["trend_h4"] + "\n"
        "━━━━━━━━━━━━━━━━━━\n"
    )

    if direction != "WAIT":

        text += (
            "🎯 ENTRY: " + str(round(data["entry"], 3)) + "\n"
            "🛑 SL: " + str(round(data["sl"], 3)) + "\n"
            "🥇 TP1: " + str(round(data["tp1"], 3)) + "\n"
            "🥈 TP2: " + str(round(data["tp2"], 3)) + "\n"
            "🥉 TP3: " + str(round(data["tp3"], 3)) + "\n"
        )

    else:

        text += (
            "⏳ Нет сильного подтверждения.\n"
            "Не входить без сигнала.\n"
        )

    text += (
        "━━━━━━━━━━━━━━━━━━\n"
        "⏰ " + now + "\n"
        "⚠️ Цена Bybit " + SYMBOL + "\n"
        "Это не подтверждённая цена CFD XAUUSD.s.\n"
        "Сигнал не гарантирует прибыль."
    )

    return text


# =========================================================
# IMPULSE
# =========================================================

def impulse_text():

    df = get_candles("5")

    last = df.iloc[-2]

    atr = float(
        calculate_indicators(df).iloc[-2]["ATR"]
    )

    candle_range = float(
        last["high"] - last["low"]
    )

    price = get_price()

    if candle_range > atr * 1.8:

        if last["close"] > last["open"]:

            direction = "🟢 СИЛЬНЫЙ ИМПУЛЬС ВВЕРХ"

        else:

            direction = "🔴 СИЛЬНЫЙ ИМПУЛЬС ВНИЗ"

        strength = round(
            candle_range / atr * 100
        )

    else:

        direction = "🟡 НЕТ СИЛЬНОГО ИМПУЛЬСА"

        strength = round(
            candle_range / atr * 100
        )

    return (
        "⚡ GOLD AI PRO IMPULSE\n"
        "━━━━━━━━━━━━━━━━━━\n"
        + direction + "\n"
        "💰 PRICE: " + str(round(price, 3)) + "\n"
        "📊 STRENGTH: " + str(strength) + "% ATR\n"
        "📈 ATR: " + str(round(atr, 3)) + "\n"
        "⏰ TIMEFRAME: M5\n"
        "━━━━━━━━━━━━━━━━━━\n"
        "Импульс показывает движение свечи,\n"
        "а не гарантирует продолжение."
    )


# =========================================================
# NEWS
# =========================================================

def news_text():

    url = (
        "https://news.google.com/rss/search?"
        "q=gold+XAUUSD+Federal+Reserve"
        "&hl=en-US&gl=US&ceid=US:en"
    )

    try:

        response = session.get(
            url,
            timeout=15
        )

        response.raise_for_status()

        root = ET.fromstring(response.content)

        items = root.findall(".//item")

        text = (
            "📰 GOLD NEWS\n"
            "━━━━━━━━━━━━━━━━━━\n"
        )

        count = 0

        for item in items[:5]:

            title = item.findtext(
                "title",
                default="News"
            )

            pubdate = item.findtext(
                "pubDate",
                default=""
            )

            text += (
                "• " + title + "\n"
                + pubdate + "\n\n"
            )

            count += 1

        if count == 0:

            return "Нет доступных новостей."

        text += (
            "━━━━━━━━━━━━━━━━━━\n"
            "Новости не являются торговым сигналом.\n"
            "Влияние на золото нужно проверять."
        )

        return text

    except Exception as e:

        logger.error("NEWS ERROR: %s", e)

        return "NEWS временно недоступны."


# =========================================================
# STATUS
# =========================================================

def status_text():

    try:

        price = get_price()

        return (
            "🟢 GOLD AI PRO ONLINE\n"
            "━━━━━━━━━━━━━━━━━━\n"
            "BYBIT API: OK\n"
            "SYMBOL: " + SYMBOL + "\n"
            "CATEGORY: " + CATEGORY + "\n"
            "PRICE: " + str(price) + "\n"
            "━━━━━━━━━━━━━━━━━━\n"
            "Котировки получены."
        )

    except Exception as e:

        return (
            "🔴 API ERROR\n"
            "━━━━━━━━━━━━━━━━━━\n"
            + str(e)
        )


# =========================================================
# TELEGRAM MENU
# =========================================================

MENU = ReplyKeyboardMarkup(
    [
        ["📊 СИГНАЛ", "⚡ ИМПУЛЬС"],
        ["📰 NEWS", "💰 ЦЕНА"],
        ["📡 STATUS", "🔄 ОБНОВИТЬ"]
    ],
    resize_keyboard=True
)


# =========================================================
# COMMANDS
# =========================================================

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):

    await update.message.reply_text(
        "🥇 GOLD AI PRO 15.0 ELITE\n\n"
        "Бесплатный анализ рынка Bybit.\n"
        "Выбери кнопку ниже.\n\n"
        "Важно: это XAUUSDT linear,\n"
        "а не подтверждённый CFD XAUUSD.s.",
        reply_markup=MENU
    )


async def signal(update: Update, context: ContextTypes.DEFAULT_TYPE):

    await update.message.reply_text(
        "⏳ Анализ рынка..."
    )

    try:

        text = signal_text()

        await update.message.reply_text(
            text,
            reply_markup=MENU
        )

    except Exception as e:

        logger.exception("SIGNAL ERROR")

        await update.message.reply_text(
            "❌ SIGNAL ERROR\n"
            + str(e),
            reply_markup=MENU
        )


async def impulse(update: Update, context: ContextTypes.DEFAULT_TYPE):

    try:

        text = impulse_text()

        await update.message.reply_text(
            text,
            reply_markup=MENU
        )

    except Exception as e:

        await update.message.reply_text(
            "❌ IMPULSE ERROR\n"
            + str(e),
            reply_markup=MENU
        )


async def news(update: Update, context: ContextTypes.DEFAULT_TYPE):

    await update.message.reply_text(
        news_text(),
        reply_markup=MENU
    )


async def price(update: Update, context: ContextTypes.DEFAULT_TYPE):

    try:

        p = get_price()

        await update.message.reply_text(
            "💰 BYBIT PRICE\n"
            + SYMBOL + "\n"
            + str(p),
            reply_markup=MENU
        )

    except Exception as e:

        await update.message.reply_text(
            "❌ PRICE ERROR\n"
            + str(e),
            reply_markup=MENU
        )


async def status(update: Update, context: ContextTypes.DEFAULT_TYPE):

    await update.message.reply_text(
        status_text(),
        reply_markup=MENU
    )


async def buttons(update: Update, context: ContextTypes.DEFAULT_TYPE):

    text = update.message.text

    if text == "📊 СИГНАЛ":

        await signal(update, context)

    elif text == "⚡ ИМПУЛЬС":

        await impulse(update, context)

    elif text == "📰 NEWS":

        await news(update, context)

    elif text == "💰 ЦЕНА":

        await price(update, context)

    elif text == "📡 STATUS":

        await status(update, context)

    elif text == "🔄 ОБНОВИТЬ":

        await signal(update, context)


# =========================================================
# AUTO SIGNAL
# =========================================================

async def auto_signal(context: ContextTypes.DEFAULT_TYPE):

    global last_signal
    global last_signal_time

    try:

        data = analyze_market()

        direction = data["direction"]

        if direction == "WAIT":

            return

        if direction == last_signal:

            if time.time() - last_signal_time < 3600:

                return

        last_signal = direction

        last_signal_time = time.time()

        text = signal_text()

        chat_id = os.getenv(
            "TELEGRAM_CHAT_ID",
            ""
        ).strip()

        if chat_id:

            await context.bot.send_message(
                chat_id=chat_id,
                text=text
            )

    except Exception:

        logger.exception("AUTO SIGNAL ERROR")


# =========================================================
# MAIN
# =========================================================

def main():

    if not BOT_TOKEN:

        raise RuntimeError(
            "BOT_TOKEN не установлен в Render Environment"
        )

    application = (
        Application.builder()
        .token(BOT_TOKEN)
        .build()
    )

    application.add_handler(
        CommandHandler("start", start)
    )

    application.add_handler(
        CommandHandler("signal", signal)
    )

    application.add_handler(
        CommandHandler("impulse", impulse)
    )

    application.add_handler(
        CommandHandler("news", news)
    )

    application.add_handler(
        CommandHandler("price", price)
    )

    application.add_handler(
        CommandHandler("status", status)
    )

    application.add_handler(
        MessageHandler(
            filters.TEXT & ~filters.COMMAND,
            buttons
        )
    )

    if application.job_queue:

        application.job_queue.run_repeating(
            auto_signal,
            interval=SCAN_SECONDS,
            first=60
        )

    logger.info(
        "GOLD AI PRO 15.0 STARTING | SYMBOL=%s",
        SYMBOL
    )

    application.run_polling(
        drop_pending_updates=True
    )


if __name__ == "__main__":

    main()
