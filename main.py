
import os
import time
import json
import logging
import threading
import requests
import pandas as pd
import xml.etree.ElementTree as ET

from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from telegram import Update, ReplyKeyboardMarkup
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    ContextTypes,
    filters,
)

# =====================================================
# GOLD AI PRO 15.0 FREE
# BYBIT XAUUSDT TRADFI PERPETUAL
# =====================================================

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()

SYMBOL = "XAUUSDT"
CATEGORY = "linear"

API_HOSTS = [
    "https://api.bybit.com",
    "https://api.bytick.com",
]

SCAN_SECONDS = 300
MIN_SIGNAL_STRENGTH = 80

STATE_FILE = "/tmp/gold_ai_state.json"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s"
)

log = logging.getLogger("GOLD_AI_15")

session = requests.Session()
session.headers.update({
    "User-Agent": "GOLD-AI-PRO-15/1.0"
})


# =====================================================
# HEALTH SERVER
# =====================================================

class HealthHandler(BaseHTTPRequestHandler):

    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"GOLD AI PRO 15.0 OK")

    def log_message(self, *args):
        pass


def start_health_server():
    port = int(os.environ.get("PORT", "10000"))

    server = ThreadingHTTPServer(
        ("0.0.0.0", port),
        HealthHandler
    )

    threading.Thread(
        target=server.serve_forever,
        daemon=True
    ).start()


# =====================================================
# STATE
# =====================================================

def load_state():
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)

        if not isinstance(data, dict):
            return {}

        return data

    except Exception:
        return {}


def save_state(data):
    try:
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(data, f)
    except Exception:
        log.exception("State save error")


# =====================================================
# BYBIT API WITH FALLBACK
# =====================================================

def bybit_get(path, params=None):

    errors = []

    for host in API_HOSTS:

        url = host + path

        try:
            response = session.get(
                url,
                params=params,
                timeout=15
            )

            response.raise_for_status()

            data = response.json()

            if data.get("retCode") != 0:
                raise RuntimeError(
                    str(data.get("retMsg", "Bybit API error"))
                )

            return data

        except Exception as e:
            errors.append(
                host + ": " + str(e)
            )

            log.warning(
                "Bybit host failed: %s | %s",
                host,
                e
            )

    raise RuntimeError(
        "Оба адреса Bybit недоступны: "
        + " | ".join(errors)
    )


# =====================================================
# LIVE PRICE
# =====================================================

def get_price():

    data = bybit_get(
        "/v5/market/tickers",
        {
            "category": CATEGORY,
            "symbol": SYMBOL
        }
    )

    server_time = int(data.get("time", 0))

    if server_time <= 0:
        raise RuntimeError("Нет времени сервера Bybit")

    now_ms = int(time.time() * 1000)

    if abs(now_ms - server_time) > 120000:
        raise RuntimeError("Время котировки устарело")

    items = data.get("result", {}).get("list", [])

    if not items:
        raise RuntimeError("Bybit не вернул цену")

    price = float(items[0].get("lastPrice", 0))

    if price <= 0:
        raise RuntimeError("Некорректная цена")

    return price


# =====================================================
# CANDLES
# =====================================================

def get_candles(interval, limit=300):

    data = bybit_get(
        "/v5/market/kline",
        {
            "category": CATEGORY,
            "symbol": SYMBOL,
            "interval": str(interval),
            "limit": limit
        }
    )

    rows = data.get("result", {}).get("list", [])

    if len(rows) < 210:
        raise RuntimeError(
            f"Недостаточно свечей M{interval}: {len(rows)}"
        )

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

    for col in [
        "open", "high", "low",
        "close", "volume"
    ]:
        df[col] = pd.to_numeric(
            df[col],
            errors="coerce"
        )

    df["time"] = pd.to_numeric(
        df["time"],
        errors="coerce"
    )

    df = df.dropna()
    df = df.sort_values("time")
    df = df.drop_duplicates("time")
    df = df.reset_index(drop=True)

    interval_seconds = int(interval) * 60
    now = time.time()

    # Убираем незакрытую свечу.
    if len(df) > 0:
        last_open = float(df.iloc[-1]["time"]) / 1000

        if last_open + interval_seconds > now:
            df = df.iloc[:-1].copy()

    if len(df) < 200:
        raise RuntimeError(
            "Недостаточно закрытых свечей"
        )

    last_open = float(df.iloc[-1]["time"]) / 1000
    candle_close_time = last_open + interval_seconds

    age = now - candle_close_time

    if age < -60:
        raise RuntimeError("Время свечи некорректно")

    if age > interval_seconds * 2 + 90:
        raise RuntimeError(
            f"Устаревшие свечи: {int(age)} секунд"
        )

    return df


# =====================================================
# INDICATORS
# =====================================================

def add_indicators(df):

    df = df.copy()

    close = df["close"]
    high = df["high"]
    low = df["low"]

    df["ema20"] = close.ewm(
        span=20,
        adjust=False
    ).mean()

    df["ema50"] = close.ewm(
        span=50,
        adjust=False
    ).mean()

    df["ema200"] = close.ewm(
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

    rs = avg_gain / avg_loss.replace(0, 0.000001)

    df["rsi"] = 100 - (100 / (1 + rs))

    previous_close = close.shift(1)

    tr = pd.concat(
        [
            high - low,
            (high - previous_close).abs(),
            (low - previous_close).abs()
        ],
        axis=1
    ).max(axis=1)

    df["atr"] = tr.ewm(
        alpha=1 / 14,
        adjust=False
    ).mean()

    ema12 = close.ewm(
        span=12,
        adjust=False
    ).mean()

    ema26 = close.ewm(
        span=26,
        adjust=False
    ).mean()

    df["macd"] = ema12 - ema26

    df["macd_signal"] = df["macd"].ewm(
        span=9,
        adjust=False
    ).mean()

    return df.dropna().reset_index(drop=True)


# =====================================================
# TIMEFRAME ANALYSIS
# =====================================================

def analyze_timeframe(name, interval):

    raw = get_candles(interval)
    df = add_indicators(raw)

    last = df.iloc[-1]

    score = 0
    reasons = []

    if last["ema20"] > last["ema50"]:
        score += 1
        reasons.append("EMA20 выше EMA50")
    else:
        score -= 1
        reasons.append("EMA20 ниже EMA50")

    if last["close"] > last["ema200"]:
        score += 1
        reasons.append("Цена выше EMA200")
    else:
        score -= 1
        reasons.append("Цена ниже EMA200")

    if last["macd"] > last["macd_signal"]:
        score += 1
        reasons.append("MACD вверх")
    else:
        score -= 1
        reasons.append("MACD вниз")

    if last["rsi"] > 55:
        score += 1
        reasons.append("RSI покупателей")

    elif last["rsi"] < 45:
        score -= 1
        reasons.append("RSI продавцов")

    return {
        "name": name,
        "score": score,
        "close": float(last["close"]),
        "rsi": float(last["rsi"]),
        "atr": float(last["atr"]),
        "open": float(last["open"]),
        "high": float(last["high"]),
        "low": float(last["low"]),
        "reasons": reasons
    }


# =====================================================
# COMPLETE MARKET ANALYSIS
# =====================================================

def analyze_market():

    # Сначала проверяем актуальную цену.
    price = get_price()

    intervals = {
        "M5": 5,
        "M15": 15,
        "H1": 60,
        "H4": 240
    }

    results = {}

    for name, interval in intervals.items():
        results[name] = analyze_timeframe(
            name,
            interval
        )

    scores = [
        item["score"]
        for item in results.values()
    ]

    total = sum(scores)

    bullish = sum(
        1 for x in scores if x > 0
    )

    bearish = sum(
        1 for x in scores if x < 0
    )

    signal = "WAIT"
    strength = 0
    reason = "Нет достаточного подтверждения"

    if total >= 9 and bullish >= 3:
        signal = "BUY"
        strength = min(
            95,
            65 + total * 3
        )
        reason = "Большинство таймфреймов подтверждает рост"

    elif total <= -9 and bearish >= 3:
        signal = "SELL"
        strength = min(
            95,
            65 + abs(total) * 3
        )
        reason = "Большинство таймфреймов подтверждает снижение"

    # Если цена слишком далеко от M15 закрытия,
    # не используем устаревшую точку входа.
    m15 = results["M15"]

    distance = abs(price - m15["close"])

    if distance > m15["atr"] * 2:
        signal = "WAIT"
        strength = 0
        reason = "Цена далеко ушла от последней свечи M15"

    # Уровни сделки.
    atr = m15["atr"]

    if signal == "BUY":

        entry = price
        sl = price - atr * 1.5
        tp1 = price + atr
        tp2 = price + atr * 2
        tp3 = price + atr * 3

    elif signal == "SELL":

        entry = price
        sl = price + atr * 1.5
        tp1 = price - atr
        tp2 = price - atr * 2
        tp3 = price - atr * 3

    else:
        entry = sl = tp1 = tp2 = tp3 = None

    # Импульс по закрытой свече M5.
    m5_raw = get_candles(5)
    m5_df = add_indicators(m5_raw)

    last5 = m5_df.iloc[-1]

    candle_body = abs(
        float(last5["close"]) - float(last5["open"])
    )

    impulse = "НЕТ"
    impulse_strength = 0

    if float(last5["atr"]) > 0:

        ratio = candle_body / float(last5["atr"])

        if ratio >= 1.2:

            if last5["close"] > last5["open"]:
                impulse = "ВВЕРХ"
            else:
                impulse = "ВНИЗ"

            impulse_strength = min(
                100,
                int(ratio * 60)
            )

    # Предупреждение о возможном развороте.
    h1 = results["H1"]

    reversal = "Нет подтверждения разворота"

    if h1["score"] > 0 and m15["score"] < 0:
        reversal = "Краткосрочное давление вниз"

    elif h1["score"] < 0 and m15["score"] > 0:
        reversal = "Краткосрочное давление вверх"

    return {
        "price": price,
        "signal": signal,
        "strength": strength,
        "reason": reason,
        "entry": entry,
        "sl": sl,
        "tp1": tp1,
        "tp2": tp2,
        "tp3": tp3,
        "results": results,
        "total": total,
        "impulse": impulse,
        "impulse_strength": impulse_strength,
        "reversal": reversal
    }


# =====================================================
# NEWS
# =====================================================

def get_news():

    url = (
        "https://news.google.com/rss/search"
        "?q=gold+OR+XAUUSD+OR+Federal+Reserve+OR+US+dollar"
        "&hl=en-US&gl=US&ceid=US:en"
    )

    response = session.get(
        url,
        timeout=15
    )

    response.raise_for_status()

    root = ET.fromstring(response.content)

    items = root.findall(".//item")[:7]

    news = []

    for item in items:

        title = item.findtext(
            "title",
            default="Без заголовка"
        )

        pub = item.findtext(
            "pubDate",
            default="Время неизвестно"
        )

        news.append(
            f"📰 {title}\n"
            f"🕒 {pub}\n"
            "📊 Влияние нужно оценивать по содержанию новости."
        )

    if not news:
        return "Новости пока не получены."

    return "\n\n".join(news)


# =====================================================
# SIGNAL FORMAT
# =====================================================

def format_signal(data):

    if data["signal"] == "BUY":
        heading = "🟢 BUY — ПОКУПКА"

    elif data["signal"] == "SELL":
        heading = "🔴 SELL — ПРОДАЖА"

    else:
        heading = "🟡 WAIT — ОЖИДАНИЕ"

    message = (
        "🥇 GOLD AI PRO 15.0 FREE\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"{heading}\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"💰 Bybit {SYMBOL}: {data['price']:.2f}\n"
        f"📊 Сила: {data['strength']}%\n"
        f"📌 Причина: {data['reason']}\n\n"
    )

    if data["entry"] is not None:

        message += (
            f"🎯 Entry: {data['entry']:.2f}\n"
            f"🛑 SL: {data['sl']:.2f}\n"
            f"✅ TP1: {data['tp1']:.2f}\n"
            f"✅ TP2: {data['tp2']:.2f}\n"
            f"✅ TP3: {data['tp3']:.2f}\n\n"
        )

    else:
        message += (
            "⛔ Нет подтверждённой точки входа.\n\n"
        )

    message += (
        f"⚡ Импульс: {data['impulse']}\n"
        f"💪 Сила импульса: {data['impulse_strength']}%\n"
        f"🔄 Разворот: {data['reversal']}\n\n"
        "📊 ТАЙМФРЕЙМЫ\n"
    )

    for name, item in data["results"].items():

        if item["score"] > 0:
            direction = "ВВЕРХ"

        elif item["score"] < 0:
            direction = "ВНИЗ"

        else:
            direction = "НЕЙТРАЛЬНО"

        message += (
            f"{name}: {direction} | "
            f"RSI {item['rsi']:.1f}\n"
        )

    message += (
        "\n⚠️ Это технический анализ, "
        "не гарантия прибыли. Сначала проверяй на демо."
    )

    return message


# =====================================================
# TELEGRAM KEYBOARD
# =====================================================

KEYBOARD = ReplyKeyboardMarkup(
    [
        ["📊 СИГНАЛ", "⚡ ИМПУЛЬС"],
        ["📰 НОВОСТИ", "🔄 РАЗВОРОТ"],
        ["💰 ЦЕНА", "ℹ️ СТАТУС"]
    ],
    resize_keyboard=True
)


# =====================================================
# TELEGRAM COMMANDS
# =====================================================

async def start(update, context):

    state = load_state()

    chats = state.get("chats", [])

    chat_id = update.effective_chat.id

    if chat_id not in chats:
        chats.append(chat_id)

    state["chats"] = chats
    save_state(state)

    await update.message.reply_text(
        "🥇 GOLD AI PRO 15.0 FREE\n\n"
        "Источник: Bybit Public API\n"
        f"Инструмент: {SYMBOL}\n"
        "Таймфреймы: M5 / M15 / H1 / H4\n\n"
        "Нажми кнопку СИГНАЛ.\n"
        "Если нет свежих данных — WAIT.",
        reply_markup=KEYBOARD
    )


async def signal_command(update, context):

    try:
        data = await __import__("asyncio").to_thread(
            analyze_market
        )

        await update.message.reply_text(
            format_signal(data),
            reply_markup=KEYBOARD
        )

    except Exception as e:

        log.exception("Signal error")

        await update.message.reply_text(
            "🟡 WAIT — НЕТ СВЕЖИХ ДАННЫХ\n\n"
            f"Причина: {str(e)[:700]}",
            reply_markup=KEYBOARD
        )


async def price_command(update, context):

    try:
        price = await __import__("asyncio").to_thread(
            get_price
        )

        await update.message.reply_text(
            f"💰 BYBIT {SYMBOL}\n"
            f"Цена: {price:.2f}",
            reply_markup=KEYBOARD
        )

    except Exception as e:

        await update.message.reply_text(
            f"Нет свежей цены:\n{str(e)[:700]}",
            reply_markup=KEYBOARD
        )


async def impulse_command(update, context):

    try:
        data = await __import__("asyncio").to_thread(
            analyze_market
        )

        await update.message.reply_text(
            f"⚡ ИМПУЛЬС {SYMBOL}\n\n"
            f"Направление: {data['impulse']}\n"
            f"Сила: {data['impulse_strength']}%\n"
            f"Цена: {data['price']:.2f}",
            reply_markup=KEYBOARD
        )

    except Exception as e:

        await update.message.reply_text(
            f"Нет данных: {str(e)[:700]}",
            reply_markup=KEYBOARD
        )


async def reversal_command(update, context):

    try:
        data = await __import__("asyncio").to_thread(
            analyze_market
        )

        await update.message.reply_text(
            "🔄 АНАЛИЗ РАЗВОРОТА\n\n"
            f"{data['reversal']}\n\n"
            f"Цена: {data['price']:.2f}\n"
            f"Сигнал: {data['signal']}",
            reply_markup=KEYBOARD
        )

    except Exception as e:

        await update.message.reply_text(
            f"Нет данных: {str(e)[:700]}",
            reply_markup=KEYBOARD
        )


async def news_command(update, context):

    try:
        news = await __import__("asyncio").to_thread(
            get_news
        )

        await update.message.reply_text(
            "📰 НОВОСТИ ЗОЛОТА\n\n" + news,
            reply_markup=KEYBOARD
        )

    except Exception as e:

        await update.message.reply_text(
            f"Новости временно недоступны: {str(e)[:500]}",
            reply_markup=KEYBOARD
        )


async def status_command(update, context):

    await update.message.reply_text(
        "🥇 GOLD AI PRO 15.0\n"
        "Источник: Bybit V5 Public API\n"
        f"Инструмент: {SYMBOL}\n"
        "Таймфреймы: M5 / M15 / H1 / H4\n"
        f"Сканирование: каждые {SCAN_SECONDS} сек.\n"
        "Автоматические сделки: выключены\n"
        "Проверка свежести данных: включена",
        reply_markup=KEYBOARD
    )


# =====================================================
# BUTTON ROUTER
# =====================================================

async def buttons(update, context):

    value = update.message.text

    actions = {
        "📊 СИГНАЛ": signal_command,
        "⚡ ИМПУЛЬС": impulse_command,
        "📰 НОВОСТИ": news_command,
        "🔄 РАЗВОРОТ": reversal_command,
        "💰 ЦЕНА": price_command,
        "ℹ️ СТАТУС": status_command
    }

    action = actions.get(value)

    if action:
        await action(update, context)


# =====================================================
# AUTOMATIC SCAN
# =====================================================

async def automatic_scan(context):

    state = load_state()
    chats = state.get("chats", [])

    if not chats:
        return

    try:

        data = await __import__("asyncio").to_thread(
            analyze_market
        )

        if data["signal"] == "WAIT":
            return

        if data["strength"] < MIN_SIGNAL_STRENGTH:
            return

        now = time.time()

        previous_signal = state.get("last_signal", "")
        previous_time = float(
            state.get("last_signal_time", 0)
        )

        # Не повторять один сигнал чаще 45 минут.
        if (
            previous_signal == data["signal"]
            and now - previous_time < 2700
        ):
            return

        state["last_signal"] = data["signal"]
        state["last_signal_time"] = now

        save_state(state)

        message = format_signal(data)

        for chat_id in chats:

            try:
                await context.bot.send_message(
                    chat_id=chat_id,
                    text=message
                )

            except Exception:
                log.exception("Telegram send error")

    except Exception:
        log.exception("Automatic scan failed")


# =====================================================
# MAIN
# =====================================================

def main():

    if not BOT_TOKEN:
        raise RuntimeError(
            "Добавь BOT_TOKEN в Render Environment"
        )

    start_health_server()

    app = (
        Application.builder()
        .token(BOT_TOKEN)
        .build()
    )

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("signal", signal_command))
    app.add_handler(CommandHandler("price", price_command))
    app.add_handler(CommandHandler("impulse", impulse_command))
    app.add_handler(CommandHandler("reversal", reversal_command))
    app.add_handler(CommandHandler("news", news_command))
    app.add_handler(CommandHandler("status", status_command))

    app.add_handler(
        MessageHandler(
            filters.TEXT & ~filters.COMMAND,
            buttons
        )
    )

    app.job_queue.run_repeating(
        automatic_scan,
        interval=SCAN_SECONDS,
        first=30
    )

    log.info("GOLD AI PRO 15.0 STARTED")

    app.run_polling(
        drop_pending_updates=True
    )


if __name__ == "__main__":
    main()
