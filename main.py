# GOLD AI PRO 13.0 FREE
# Бесплатные котировки Bybit XAUUSDT
# Python 3.11
#
# Установка:
# pip install "python-telegram-bot[job-queue]==21.10" pandas==2.2.3 requests==2.32.3

import os
import time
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
# НАСТРОЙКИ
# =====================================================

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()

SYMBOL = "XAUUSDT"
CATEGORY = "linear"
BYBIT = "https://api.bybit.com"

SCAN_SECONDS = 300
AUTO_ALERTS = True
MIN_SIGNAL_STRENGTH = 75

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s"
)

log = logging.getLogger("GOLD_AI")

session = requests.Session()
session.headers.update({"User-Agent": "GOLD-AI-PRO/13.0"})


# =====================================================
# HEALTH SERVER ДЛЯ RENDER
# =====================================================

class HealthHandler(BaseHTTPRequestHandler):

    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"GOLD AI PRO 13.0 OK")

    def log_message(self, *args):
        pass


def start_health_server():
    port = int(os.environ.get("PORT", 10000))
    server = ThreadingHTTPServer(("0.0.0.0", port), HealthHandler)
    threading.Thread(
        target=server.serve_forever,
        daemon=True
    ).start()


# =====================================================
# BYBIT API
# =====================================================

def bybit_get(path, params=None):
    url = BYBIT + path

    response = session.get(
        url,
        params=params,
        timeout=15
    )

    response.raise_for_status()
    data = response.json()

    if data.get("retCode") != 0:
        raise RuntimeError(data.get("retMsg", "Ошибка Bybit"))

    return data


def get_price():
    data = bybit_get(
        "/v5/market/tickers",
        {
            "category": CATEGORY,
            "symbol": SYMBOL
        }
    )

    items = data["result"]["list"]

    if not items:
        raise RuntimeError("Bybit не вернул цену")

    price = float(items[0]["lastPrice"])

    if price <= 0:
        raise RuntimeError("Некорректная цена")

    return price


def get_candles(interval, limit=250):
    data = bybit_get(
        "/v5/market/kline",
        {
            "category": CATEGORY,
            "symbol": SYMBOL,
            "interval": str(interval),
            "limit": limit
        }
    )

    rows = data["result"]["list"]

    if len(rows) < 100:
        raise RuntimeError("Недостаточно свечей")

    df = pd.DataFrame(
        rows,
        columns=[
            "time", "open", "high",
            "low", "close", "volume", "turnover"
        ]
    )

    for col in ["open", "high", "low", "close", "volume"]:
        df[col] = pd.to_numeric(df[col], errors="coerce")

    df["time"] = pd.to_numeric(df["time"], errors="coerce")

    df = df.dropna().sort_values("time").reset_index(drop=True)

    # Последняя свеча может быть ещё не закрыта.
    df = df.iloc[:-1].copy()

    if len(df) < 80:
        raise RuntimeError("Мало закрытых свечей")

    last_time = int(df.iloc[-1]["time"])
    age_minutes = (time.time() * 1000 - last_time) / 60000

    if age_minutes > int(interval) * 2 + 10:
        raise RuntimeError("Свечи устарели")

    return df


# =====================================================
# ИНДИКАТОРЫ
# =====================================================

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

    avg_gain = gain.ewm(
        alpha=1 / 14,
        adjust=False
    ).mean()

    avg_loss = loss.ewm(
        alpha=1 / 14,
        adjust=False
    ).mean()

    rs = avg_gain / avg_loss.replace(0, 0.0000001)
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

    df["atr_average"] = df["atr"].rolling(20).mean()

    df["volume_average"] = df["volume"].rolling(20).mean()

    df["macd"] = (
        close.ewm(span=12, adjust=False).mean()
        - close.ewm(span=26, adjust=False).mean()
    )

    df["macd_signal"] = df["macd"].ewm(
        span=9,
        adjust=False
    ).mean()

    return df.dropna().reset_index(drop=True)


# =====================================================
# АНАЛИЗ ОДНОГО ТАЙМФРЕЙМА
# =====================================================

def analyze_timeframe(interval):
    raw = get_candles(interval)
    df = add_indicators(raw)

    last = df.iloc[-1]
    previous = df.iloc[-2]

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
        reasons.append("RSI подтверждает покупателей")

    elif last["rsi"] < 45:
        score -= 1
        reasons.append("RSI подтверждает продавцов")

    # Сильная перекупленность/перепроданность —
    # не самостоятельный сигнал разворота.
    if last["rsi"] > 75 or last["rsi"] < 25:
        reasons.append("RSI в экстремальной зоне")

    return {
        "score": score,
        "price": float(last["close"]),
        "rsi": float(last["rsi"]),
        "atr": float(last["atr"]),
        "atr_average": float(last["atr_average"]),
        "volume": float(last["volume"]),
        "volume_average": float(last["volume_average"]),
        "previous_close": float(previous["close"]),
        "close": float(last["close"]),
        "high": float(last["high"]),
        "low": float(last["low"]),
        "reasons": reasons
    }


# =====================================================
# ПОЛНЫЙ АНАЛИЗ РЫНКА
# =====================================================

def analyze_market():
    intervals = {
        "M5": 5,
        "M15": 15,
        "H1": 60,
        "H4": 240
    }

    results = {}

    for name, interval in intervals.items():
        results[name] = analyze_timeframe(interval)

    scores = [x["score"] for x in results.values()]
    total = sum(scores)

    buy_count = sum(1 for x in scores if x > 0)
    sell_count = sum(1 for x in scores if x < 0)

    price = get_price()

    m5 = results["M5"]
    m15 = results["M15"]
    h1 = results["H1"]
    h4 = results["H4"]

    # Проверка бокового рынка.
    side_market = (
        abs(total) <= 2
        or (buy_count == 2 and sell_count == 2)
    )

    # Основной сигнал.
    if side_market:
        signal = "WAIT"
        strength = 0
        explanation = "Нет согласованного направления"

    elif total >= 8 and buy_count >= 3:
        signal = "BUY"
        strength = min(95, 60 + total * 4)
        explanation = "Большинство таймфреймов направлено вверх"

    elif total <= -8 and sell_count >= 3:
        signal = "SELL"
        strength = min(95, 60 + abs(total) * 4)
        explanation = "Большинство таймфреймов направлено вниз"

    else:
        signal = "WAIT"
        strength = 0
        explanation = "Недостаточно подтверждений"

    # Импульс.
    impulse = "НЕТ"
    impulse_strength = 0

    if m5["atr_average"] > 0:
        atr_ratio = m5["atr"] / m5["atr_average"]

        if atr_ratio >= 1.5:
            if m5["close"] > m5["previous_close"]:
                impulse = "ВВЕРХ"
            elif m5["close"] < m5["previous_close"]:
                impulse = "ВНИЗ"

            impulse_strength = min(
                100,
                int(atr_ratio * 40)
            )

    # Предупреждение о возможном изменении направления.
    reversal = "Нет подтверждённого разворота"

    if (
        h1["score"] > 0
        and m5["score"] < 0
        and m15["score"] < 0
    ):
        reversal = "Предупреждение: краткосрочное давление вниз"

    elif (
        h1["score"] < 0
        and m5["score"] > 0
        and m15["score"] > 0
    ):
        reversal = "Предупреждение: краткосрочное давление вверх"

    # Ориентировочные уровни риска.
    atr = max(m15["atr"], m5["atr"])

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

    return {
        "price": price,
        "signal": signal,
        "strength": strength,
        "explanation": explanation,
        "impulse": impulse,
        "impulse_strength": impulse_strength,
        "reversal": reversal,
        "entry": entry,
        "sl": sl,
        "tp1": tp1,
        "tp2": tp2,
        "tp3": tp3,
        "results": results,
        "total": total
    }


# =====================================================
# НОВОСТИ
# =====================================================

def get_news():
    url = (
        "https://news.google.com/rss/search"
        "?q=gold+OR+XAUUSD+OR+Federal+Reserve+OR+US+dollar"
        "&hl=en-US&gl=US&ceid=US:en"
    )

    response = session.get(url, timeout=15)
    response.raise_for_status()

    root = ET.fromstring(response.content)

    items = root.findall(".//item")[:7]

    news = []

    for item in items:
        title = item.findtext("title", default="Без заголовка")
        pub = item.findtext("pubDate", default="")

        low = title.lower()

        positive = [
            "gold rises", "gold gains", "gold jumps",
            "dollar falls", "rate cut", "safe haven",
            "geopolitical", "gold higher"
        ]

        negative = [
            "gold falls", "gold drops", "gold slides",
            "dollar rises", "rate hike", "gold lower"
        ]

        up = any(word in low for word in positive)
        down = any(word in low for word in negative)

        if up and not down:
            impact = "Возможное давление ВВЕРХ"
        elif down and not up:
            impact = "Возможное давление ВНИЗ"
        else:
            impact = "Направление не определено"

        news.append(
            f"📰 {title}\n"
            f"🕒 {pub}\n"
            f"📊 {impact}"
        )

    if not news:
        return "Новости пока не получены."

    return "\n\n".join(news)


# =====================================================
# ФОРМАТ СИГНАЛА
# =====================================================

def format_signal(data):
    signal = data["signal"]

    if signal == "BUY":
        heading = "🟢 BUY — ПОКУПАТЕЛИ"
    elif signal == "SELL":
        heading = "🔴 SELL — ПРОДАВЦЫ"
    else:
        heading = "🟡 WAIT — ОЖИДАНИЕ"

    text = (
        "🥇 GOLD AI PRO 13.0 FREE\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"{heading}\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"💰 Bybit {SYMBOL}: {data['price']:.2f}\n"
        f"📊 Сила сигнала: {data['strength']}%\n"
        f"📌 Причина: {data['explanation']}\n\n"
    )

    if data["entry"] is not None:
        text += (
            f"🎯 Entry: {data['entry']:.2f}\n"
            f"🛑 SL: {data['sl']:.2f}\n"
            f"✅ TP1: {data['tp1']:.2f}\n"
            f"✅ TP2: {data['tp2']:.2f}\n"
            f"✅ TP3: {data['tp3']:.2f}\n\n"
        )
    else:
        text += "⛔ Нет подтверждённой точки входа.\n\n"

    text += (
        f"⚡ Импульс: {data['impulse']}\n"
        f"💪 Сила импульса: {data['impulse_strength']}%\n\n"
        f"🔄 Разворот: {data['reversal']}\n\n"
        "📊 ТАЙМФРЕЙМЫ\n"
    )

    for name, item in data["results"].items():
        direction = (
            "ВВЕРХ" if item["score"] > 0
            else "ВНИЗ" if item["score"] < 0
            else "НЕЙТРАЛЬНО"
        )

        text += (
            f"{name}: {direction} | "
            f"RSI {item['rsi']:.1f}\n"
        )

    text += (
        "\n⚠️ Это технический анализ, "
        "а не гарантия движения цены."
    )

    return text


# =====================================================
# TELEGRAM
# =====================================================

KEYBOARD = ReplyKeyboardMarkup(
    [
        ["📊 СИГНАЛ", "⚡ ИМПУЛЬС"],
        ["📰 НОВОСТИ", "🔄 РАЗВОРОТ"],
        ["💰 ЦЕНА", "ℹ️ СТАТУС"]
    ],
    resize_keyboard=True
)


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id

    chats = context.application.bot_data.setdefault("chats", set())
    chats.add(chat_id)

    await update.message.reply_text(
        "🥇 GOLD AI PRO 13.0 FREE\n\n"
        "Бесплатный анализ Bybit XAUUSDT.\n"
        "Кнопки находятся ниже.\n\n"
        "⚠️ Сначала проверяй сигналы на демо.",
        reply_markup=KEYBOARD
    )


async def signal_command(update, context):
    try:
        data = analyze_market()
        await update.message.reply_text(
            format_signal(data),
            reply_markup=KEYBOARD
        )
    except Exception as e:
        log.exception("Signal error")
        await update.message.reply_text(
            f"🟡 WAIT\nНет надёжных свежих данных.\nПричина: {e}"
        )


async def price_command(update, context):
    try:
        price = get_price()
        await update.message.reply_text(
            f"💰 BYBIT {SYMBOL}\nЦена: {price:.2f}"
        )
    except Exception as e:
        await update.message.reply_text(
            f"Нет свежей цены: {e}"
        )


async def impulse_command(update, context):
    try:
        data = analyze_market()

        await update.message.reply_text(
            f"⚡ ИМПУЛЬС {SYMBOL}\n\n"
            f"Направление: {data['impulse']}\n"
            f"Сила: {data['impulse_strength']}%\n"
            f"Цена: {data['price']:.2f}\n\n"
            "Импульс не является гарантией продолжения движения."
        )
    except Exception as e:
        await update.message.reply_text(
            f"Нет свежих данных: {e}"
        )


async def reversal_command(update, context):
    try:
        data = analyze_market()

        await update.message.reply_text(
            f"🔄 АНАЛИЗ РАЗВОРОТА\n\n"
            f"{data['reversal']}\n\n"
            f"Цена: {data['price']:.2f}\n"
            f"Сигнал: {data['signal']}"
        )
    except Exception as e:
        await update.message.reply_text(
            f"Нет свежих данных: {e}"
        )


async def news_command(update, context):
    try:
        news = get_news()
        await update.message.reply_text(
            "📰 НОВОСТИ ЗОЛОТА И ДОЛЛАРА\n\n" + news
        )
    except Exception as e:
        await update.message.reply_text(
            f"Новости временно недоступны: {e}"
        )


async def status_command(update, context):
    await update.message.reply_text(
        "🟢 GOLD AI PRO 13.0\n"
        "Источник: Bybit V5 API\n"
        f"Инструмент: {SYMBOL}\n"
        "Таймфреймы: M5 / M15 / H1 / H4\n"
        f"Проверка: каждые {SCAN_SECONDS} секунд\n"
        "Режим: анализ без автоматических сделок"
    )


async def buttons(update, context):
    text = update.message.text

    if text == "📊 СИГНАЛ":
        await signal_command(update, context)

    elif text == "⚡ ИМПУЛЬС":
        await impulse_command(update, context)

    elif text == "📰 НОВОСТИ":
        await news_command(update, context)

    elif text == "🔄 РАЗВОРОТ":
        await reversal_command(update, context)

    elif text == "💰 ЦЕНА":
        await price_command(update, context)

    elif text == "ℹ️ СТАТУС":
        await status_command(update, context)


# =====================================================
# АВТОМАТИЧЕСКИЙ МОНИТОРИНГ
# =====================================================

async def automatic_scan(context: ContextTypes.DEFAULT_TYPE):
    if not AUTO_ALERTS:
        return

    chats = context.application.bot_data.get("chats", set())

    if not chats:
        return

    try:
        data = analyze_market()

        if data["signal"] == "WAIT":
            return

        if data["strength"] < MIN_SIGNAL_STRENGTH:
            return

        key = (
            data["signal"],
            round(data["price"], 1)
        )

        previous = context.application.bot_data.get("last_alert")

        if previous == key:
            return

        context.application.bot_data["last_alert"] = key

        message = format_signal(data)

        for chat_id in list(chats):
            try:
                await context.bot.send_message(
                    chat_id=chat_id,
                    text=message
                )
            except Exception:
                log.exception("Telegram send error")

    except Exception:
        log.exception("Automatic scan error")


# =====================================================
# ЗАПУСК
# =====================================================

def main():
    if not BOT_TOKEN:
        raise RuntimeError(
            "Добавь BOT_TOKEN в Environment на Render"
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
        first=20
    )

    log.info("GOLD AI PRO 13.0 STARTED")

    app.run_polling(
        drop_pending_updates=True
    )


if __name__ == "__main__":
    main()
