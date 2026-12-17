
import os
import time
import math
import asyncio
import logging
import threading
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from http.server import HTTPServer, BaseHTTPRequestHandler

import requests

from telegram import Update, ReplyKeyboardMarkup
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    ContextTypes,
    filters,
)

# =========================================================
# GOLD AI PRO 12.0 ELITE
# TELEGRAM GOLD ANALYSIS BOT
# BYBIT PUBLIC MARKET DATA
# =========================================================

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()

# ВАЖНО: Bybit инструмент может отличаться от брокерского XAUUSD.
# Укажи существующий на Bybit символ в Render Environment.
SYMBOL = os.getenv("SYMBOL", "XAUTUSDT").upper().strip()

CATEGORY = os.getenv("CATEGORY", "linear").strip()

SCAN_SECONDS = int(os.getenv("SCAN_SECONDS", "300"))
MIN_SIGNAL_SCORE = int(os.getenv("MIN_SIGNAL_SCORE", "75"))
MAX_DATA_AGE = int(os.getenv("MAX_DATA_AGE", "900"))

AUTO_ALERTS = os.getenv("AUTO_ALERTS", "true").lower() == "true"

NEWS_ENABLED = True
NEWS_INTERVAL = 600

BYBIT_URL = "https://api.bybit.com"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s"
)

log = logging.getLogger("GOLD_AI_PRO")

session = requests.Session()

session.headers.update({
    "User-Agent": "GOLD-AI-PRO/12.0",
    "Accept": "application/json"
})

state = {
    "last_price": None,
    "last_update": 0,
    "last_signal": "WAIT",
    "last_message": "Ожидание рынка",
    "last_score": 0,
    "last_news": "Новости ещё не загружены",
    "last_impulse": "Импульс не определён",
    "last_auto": 0,
    "last_error": "",
    "last_data": None,
    "last_candle_time": 0,
}

lock = threading.Lock()

# =========================================================
# TELEGRAM KEYBOARD
# =========================================================

KEYBOARD = ReplyKeyboardMarkup(
    [
        ["📊 SIGNAL", "🚀 IMPULSE"],
        ["📰 NEWS", "📈 MARKET"],
        ["💼 MY TRADE", "❤️ STATUS"],
        ["🔄 REFRESH", "🔔 AUTO ALERT"],
    ],
    resize_keyboard=True
)

# =========================================================
# HTTP HEALTH SERVER FOR RENDER
# =========================================================

class HealthHandler(BaseHTTPRequestHandler):

    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.end_headers()

        self.wfile.write(
            b"GOLD AI PRO 12.0 ELITE IS RUNNING"
        )

    def log_message(self, format, *args):
        return


def start_health_server():
    port = int(os.environ.get("PORT", "10000"))

    server = HTTPServer(("0.0.0.0", port), HealthHandler)

    log.info("Health server started on port %s", port)

    server.serve_forever()


# =========================================================
# MARKET DATA
# =========================================================

def get_klines(interval, limit=200):

    url = BYBIT_URL + "/v5/market/kline"

    params = {
        "category": CATEGORY,
        "symbol": SYMBOL,
        "interval": str(interval),
        "limit": limit
    }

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

    rows = data["result"]["list"]

    if not rows:
        raise Exception("Нет свечей от Bybit")

    rows.reverse()

    candles = []

    for row in rows:

        candles.append({
            "time": int(row[0]) // 1000,
            "open": float(row[1]),
            "high": float(row[2]),
            "low": float(row[3]),
            "close": float(row[4]),
            "volume": float(row[5]),
        })

    return candles


# =========================================================
# TECHNICAL INDICATORS
# =========================================================

def ema(values, period):

    if len(values) < period:
        return None

    alpha = 2 / (period + 1)

    result = values[0]

    for value in values[1:]:

        result = alpha * value + (1 - alpha) * result

    return result


def rsi(values, period=14):

    if len(values) < period + 1:
        return 50

    gains = []
    losses = []

    for i in range(1, len(values)):

        change = values[i] - values[i - 1]

        gains.append(max(change, 0))
        losses.append(max(-change, 0))

    avg_gain = sum(gains[-period:]) / period
    avg_loss = sum(losses[-period:]) / period

    if avg_loss == 0:
        return 100

    rs = avg_gain / avg_loss

    return 100 - (100 / (1 + rs))


def atr(candles, period=14):

    if len(candles) < period + 1:
        return 0

    trs = []

    for i in range(1, len(candles)):

        current = candles[i]

        previous = candles[i - 1]

        tr = max(
            current["high"] - current["low"],
            abs(current["high"] - previous["close"]),
            abs(current["low"] - previous["close"])
        )

        trs.append(tr)

    return sum(trs[-period:]) / period


# =========================================================
# MARKET ANALYSIS
# =========================================================

def analyze():

    m5 = get_klines("5")
    m15 = get_klines("15")
    h1 = get_klines("60")
    h4 = get_klines("240")

    # Последняя свеча может быть незакрыта.
    # Используем закрытые свечи для сигналов.
    now = int(time.time())

    def closed(candles, minutes):

        return [
            c for c in candles
            if c["time"] + minutes * 60 <= now
        ]

    m5 = closed(m5, 5)
    m15 = closed(m15, 15)
    h1 = closed(h1, 60)
    h4 = closed(h4, 240)

    if min(len(m5), len(m15), len(h1), len(h4)) < 60:

        raise Exception("Недостаточно закрытых свечей")

    price = m5[-1]["close"]

    candle_age = now - m5[-1]["time"]

    if candle_age > MAX_DATA_AGE:

        raise Exception("Данные рынка устарели")

    c5 = [x["close"] for x in m5]
    c15 = [x["close"] for x in m15]
    c1 = [x["close"] for x in h1]
    c4 = [x["close"] for x in h4]

    e20_5 = ema(c5, 20)
    e50_5 = ema(c5, 50)

    e20_15 = ema(c15, 20)
    e50_15 = ema(c15, 50)

    e20_1 = ema(c1, 20)
    e50_1 = ema(c1, 50)

    e20_4 = ema(c4, 20)
    e50_4 = ema(c4, 50)

    r = rsi(c15)
    a = atr(m15)

    score_buy = 0
    score_sell = 0

    # M5
    if e20_5 > e50_5:
        score_buy += 10
    elif e20_5 < e50_5:
        score_sell += 10

    # M15
    if e20_15 > e50_15:
        score_buy += 25
    elif e20_15 < e50_15:
        score_sell += 25

    # H1
    if e20_1 > e50_1:
        score_buy += 25
    elif e20_1 < e50_1:
        score_sell += 25

    # H4
    if e20_4 > e50_4:
        score_buy += 25
    elif e20_4 < e50_4:
        score_sell += 25

    # RSI
    if 52 <= r <= 68:
        score_buy += 15

    elif 32 <= r <= 48:
        score_sell += 15

    signal = "WAIT"

    score = max(score_buy, score_sell)

    if score_buy >= MIN_SIGNAL_SCORE and score_buy > score_sell:

        signal = "BUY"

    elif score_sell >= MIN_SIGNAL_SCORE and score_sell > score_buy:

        signal = "SELL"

    # Оценка риска и стопа
    if a <= 0:

        raise Exception("ATR не рассчитан")

    sl_distance = a * 1.5

    if signal == "BUY":

        entry = price
        sl = entry - sl_distance

        tp1 = entry + sl_distance
        tp2 = entry + sl_distance * 2
        tp3 = entry + sl_distance * 3

    elif signal == "SELL":

        entry = price
        sl = entry + sl_distance

        tp1 = entry - sl_distance
        tp2 = entry - sl_distance * 2
        tp3 = entry - sl_distance * 3

    else:

        entry = price
        sl = 0
        tp1 = 0
        tp2 = 0
        tp3 = 0

    # Импульс по последней закрытой M15-свече
    candle = m15[-1]

    candle_body = abs(candle["close"] - candle["open"])

    impulse = "СЛАБЫЙ"

    if candle_body > a * 0.8:

        if candle["close"] > candle["open"]:
            impulse = "ВОЗМОЖЕН СИЛЬНЫЙ РОСТ"

        else:
            impulse = "ВОЗМОЖНО СИЛЬНОЕ ПАДЕНИЕ"

    result = {
        "signal": signal,
        "price": price,
        "score": score,
        "buy_score": score_buy,
        "sell_score": score_sell,
        "rsi": r,
        "atr": a,
        "entry": entry,
        "sl": sl,
        "tp1": tp1,
        "tp2": tp2,
        "tp3": tp3,
        "impulse": impulse,
        "time": m5[-1]["time"],
        "candle_age": candle_age,
    }

    with lock:

        state["last_price"] = price
        state["last_update"] = now
        state["last_signal"] = signal
        state["last_score"] = score
        state["last_data"] = result
        state["last_candle_time"] = m5[-1]["time"]
        state["last_impulse"] = impulse
        state["last_error"] = ""

    return result


# =========================================================
# SIGNAL CARD
# =========================================================

def signal_card(data):

    signal = data["signal"]

    if signal == "BUY":
        title = "🟢 BUY — ПОКУПКА"

    elif signal == "SELL":
        title = "🔴 SELL — ПРОДАЖА"

    else:
        title = "🟡 WAIT — ОЖИДАНИЕ"

    text = (
        "🥇 GOLD AI PRO 12.0 ELITE\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"{title}\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"Инструмент: {SYMBOL}\n"
        f"Цена: {data['price']:.3f}\n"
        f"Сила сигнала: {data['score']}%\n"
        f"RSI: {data['rsi']:.1f}\n"
        f"ATR: {data['atr']:.3f}\n"
        "━━━━━━━━━━━━━━━━━━\n"
    )

    if signal != "WAIT":

        text += (
            f"ENTRY: {data['entry']:.3f}\n"
            f"STOP LOSS: {data['sl']:.3f}\n"
            f"TAKE PROFIT 1: {data['tp1']:.3f}\n"
            f"TAKE PROFIT 2: {data['tp2']:.3f}\n"
            f"TAKE PROFIT 3: {data['tp3']:.3f}\n"
            "━━━━━━━━━━━━━━━━━━\n"
        )

    else:

        text += (
            "Нет подтверждённого направления.\n"
            "Не открывать сделку по этому сигналу.\n"
            "━━━━━━━━━━━━━━━━━━\n"
        )

    text += (
        f"Импульс: {data['impulse']}\n"
        f"Свеча: {data['candle_age']} сек. назад\n"
        "━━━━━━━━━━━━━━━━━━\n"
        "Анализ, не гарантия прибыли."
    )

    return text


# =========================================================
# NEWS
# =========================================================

def get_news():

    url = (
        "https://news.google.com/rss/search?"
        "q=gold+XAUUSD+Federal+Reserve+inflation"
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

        news = []

        for item in items[:8]:

            title = item.findtext("title", "")

            pub = item.findtext("pubDate", "")

            if title:

                news.append(
                    f"• {title}\n🕒 {pub}"
                )

        if not news:

            return "Новости не найдены."

        return "\n\n".join(news)

    except Exception as e:

        log.warning("NEWS ERROR: %s", e)

        return "Не удалось загрузить новости."


def news_impact(news):

    text = news.lower()

    up_words = [
        "inflation", "war", "conflict",
        "weak dollar", "rate cut",
        "gold rises", "safe haven"
    ]

    down_words = [
        "strong dollar", "rate hike",
        "gold falls", "yields rise",
        "hawkish", "selling"
    ]

    up = sum(1 for x in up_words if x in text)

    down = sum(1 for x in down_words if x in text)

    if up > down:

        return "🟢 ВОЗМОЖНО ПОДДЕРЖИВАЮТ РОСТ ЗОЛОТА"

    if down > up:

        return "🔴 ВОЗМОЖНО ДАВЯТ НА ЗОЛОТО"

    return "🟡 СМЕШАННЫЕ НОВОСТИ — НАПРАВЛЕНИЕ НЕЯСНО"


# =========================================================
# TELEGRAM COMMANDS
# =========================================================

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):

    await update.message.reply_text(
        "🥇 GOLD AI PRO 12.0 ELITE\n\n"
        "Бот анализа рынка золота.\n"
        "Нажми SIGNAL для анализа.\n\n"
        "Данные: Bybit public API.\n"
        "Инструмент: " + SYMBOL,
        reply_markup=KEYBOARD
    )


async def signal_command(update, context):

    await update.message.reply_text(
        "⏳ Анализирую рынок..."
    )

    try:

        data = await asyncio.to_thread(analyze)

        await update.message.reply_text(
            signal_card(data),
            reply_markup=KEYBOARD
        )

    except Exception as e:

        log.error("SIGNAL ERROR: %s", e)

        await update.message.reply_text(
            "🟡 WAIT\n"
            "━━━━━━━━━━━━━━━━━━\n"
            "Нет свежих надёжных данных.\n"
            "Сигнал не сформирован.\n\n"
            f"Причина: {str(e)[:250]}",
            reply_markup=KEYBOARD
        )


async def impulse_command(update, context):

    try:

        data = await asyncio.to_thread(analyze)

        await update.message.reply_text(
            "🚀 GOLD AI PRO — IMPULSE\n"
            "━━━━━━━━━━━━━━━━━━\n"
            f"Цена: {data['price']:.3f}\n"
            f"Импульс: {data['impulse']}\n"
            f"RSI: {data['rsi']:.1f}\n"
            f"ATR: {data['atr']:.3f}\n"
            "━━━━━━━━━━━━━━━━━━\n"
            "Это оценка движения, не гарантия.",
            reply_markup=KEYBOARD
        )

    except Exception as e:

        await update.message.reply_text(
            "Нет свежих данных.\n" + str(e)[:250]
        )


async def news_command(update, context):

    await update.message.reply_text(
        "📰 GOLD NEWS\n"
        "━━━━━━━━━━━━━━━━━━\n"
        "Загружаю новости..."
    )

    news = await asyncio.to_thread(get_news)

    impact = news_impact(news)

    await update.message.reply_text(
        "📰 НОВОСТИ ЗОЛОТА\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"{impact}\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"{news[:3500]}\n"
        "━━━━━━━━━━━━━━━━━━\n"
        "Новостной фильтр не является прогнозом.",
        reply_markup=KEYBOARD
    )


async def market_command(update, context):

    try:

        data = await asyncio.to_thread(analyze)

        await update.message.reply_text(
            "📈 MARKET STATUS\n"
            "━━━━━━━━━━━━━━━━━━\n"
            f"Инструмент: {SYMBOL}\n"
            f"Цена: {data['price']:.3f}\n"
            f"RSI: {data['rsi']:.1f}\n"
            f"ATR: {data['atr']:.3f}\n"
            f"BUY score: {data['buy_score']}\n"
            f"SELL score: {data['sell_score']}\n"
            f"Signal: {data['signal']}\n"
            "━━━━━━━━━━━━━━━━━━",
            reply_markup=KEYBOARD
        )

    except Exception as e:

        await update.message.reply_text(
            "Рынок недоступен.\n" + str(e)[:250]
        )


async def my_trade(update, context):

    await update.message.reply_text(
        "💼 MY TRADE\n"
        "━━━━━━━━━━━━━━━━━━\n"
        "Бот не открывает сделки автоматически.\n"
        "Здесь ты можешь отслеживать сигнал.\n\n"
        "Для входа используй свою торговую платформу.\n"
        "━━━━━━━━━━━━━━━━━━",
        reply_markup=KEYBOARD
    )


async def status_command(update, context):

    with lock:

        price = state["last_price"]
        last_update = state["last_update"]
        signal = state["last_signal"]
        error = state["last_error"]

    if price is None:

        price_text = "Нет цены"

    else:

        price_text = f"{price:.3f}"

    if last_update:

        age = int(time.time() - last_update)

    else:

        age = -1

    if age >= 0:

        update_text = f"{age} сек. назад"

    else:

        update_text = "Нет данных"

    await update.message.reply_text(
        "❤️ GOLD AI PRO STATUS\n"
        "━━━━━━━━━━━━━━━━━━\n"
        "Бот: RUNNING\n"
        f"Инструмент: {SYMBOL}\n"
        f"Цена: {price_text}\n"
        f"Последний анализ: {update_text}\n"
        f"Сигнал: {signal}\n"
        f"Ошибка: {error or 'нет'}\n"
        "━━━━━━━━━━━━━━━━━━",
        reply_markup=KEYBOARD
    )


async def refresh_command(update, context):

    await signal_command(update, context)


async def auto_alert_command(update, context):

    global AUTO_ALERTS

    AUTO_ALERTS = not AUTO_ALERTS

    await update.message.reply_text(
        "🔔 AUTO ALERT: "
        + ("ВКЛЮЧЕН" if AUTO_ALERTS else "ВЫКЛЮЧЕН"),
        reply_markup=KEYBOARD
    )


async def text_handler(update, context):

    text = update.message.text.strip()

    if text == "📊 SIGNAL":

        await signal_command(update, context)

    elif text == "🚀 IMPULSE":

        await impulse_command(update, context)

    elif text == "📰 NEWS":

        await news_command(update, context)

    elif text == "📈 MARKET":

        await market_command(update, context)

    elif text == "💼 MY TRADE":

        await my_trade(update, context)

    elif text == "❤️ STATUS":

        await status_command(update, context)

    elif text == "🔄 REFRESH":

        await refresh_command(update, context)

    elif text == "🔔 AUTO ALERT":

        await auto_alert_command(update, context)

    else:

        await update.message.reply_text(
            "Выбери команду в меню.",
            reply_markup=KEYBOARD
        )


# =========================================================
# AUTO SIGNAL
# =========================================================

async def auto_signal(context: ContextTypes.DEFAULT_TYPE):

    if not AUTO_ALERTS:

        return

    chat_id = context.job.chat_id

    try:

        data = await asyncio.to_thread(analyze)

        signal = data["signal"]

        if signal == "WAIT":

            return

        with lock:

            last_signal = state["last_auto"]

        current = int(time.time())

        # Не отправлять одинаковые сигналы слишком часто.
        if current - last_signal < 1800:

            return

        with lock:

            state["last_auto"] = current

        await context.bot.send_message(
            chat_id=chat_id,
            text=signal_card(data)
        )

    except Exception as e:

        log.error("AUTO SIGNAL ERROR: %s", e)


# =========================================================
# APPLICATION
# =========================================================

def main():

    if not BOT_TOKEN:

        raise RuntimeError(
            "BOT_TOKEN отсутствует в Render Environment"
        )

    threading.Thread(
        target=start_health_server,
        daemon=True
    ).start()

    app = Application.builder().token(BOT_TOKEN).build()

    app.add_handler(
        CommandHandler("start", start)
    )

    app.add_handler(
        CommandHandler("signal", signal_command)
    )

    app.add_handler(
        CommandHandler("impulse", impulse_command)
    )

    app.add_handler(
        CommandHandler("news", news_command)
    )

    app.add_handler(
        CommandHandler("status", status_command)
    )

    app.add_handler(
        MessageHandler(
            filters.TEXT & ~filters.COMMAND,
            text_handler
        )
    )

    log.info(
        "GOLD AI PRO 12.0 ELITE STARTED | SYMBOL=%s",
        SYMBOL
    )

    app.run_polling(
        drop_pending_updates=True
    )


if __name__ == "__main__":

    main()
