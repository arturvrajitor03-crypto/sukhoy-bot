
import os
import time
import asyncio
import logging
import threading
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer

import requests
from telegram import Update, ReplyKeyboardMarkup
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    ContextTypes,
    filters,
)

# ==================================================
# GOLD AI PRO 17.0 — FREE XAU/USD SOURCE
# Source: XAUS, not Bybit and not your broker's MT5
# ==================================================

TOKEN = os.getenv("BOT_TOKEN", "").strip()
API = "https://xaus.com/api/v1"
SCAN_SECONDS = 60
ALERT_COOLDOWN = 900

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s"
)

last_alert = {}
last_signal = {}
last_market = None

KEYBOARD = ReplyKeyboardMarkup(
    [
        ["📊 СИГНАЛ", "🚀 ИМПУЛЬС"],
        ["💰 ЦЕНА", "📡 СТАТУС"],
    ],
    resize_keyboard=True
)


def get_json(url):
    r = requests.get(url, timeout=15)
    r.raise_for_status()
    return r.json()


def get_market():
    spot = get_json(API + "/spot?compact=1")
    chart = get_json(
        API + "/chart?symbol=xau&range=5d&interval=5m"
    )

    price = spot.get("spot_usd_oz")
    state = spot.get("data_state", {})
    points = chart.get("points", [])

    if not price or not points:
        raise ValueError("Источник не вернул цену или свечи")

    if state.get("status") != "fresh":
        raise ValueError("Цена золота устарела или недоступна")

    age = state.get("age_seconds")
    if age is None or age > 180:
        raise ValueError("Котировка старше 3 минут")

    candles = []
    for p in points:
        try:
            candles.append({
                "t": int(p["t"]),
                "o": float(p["o"]),
                "h": float(p["h"]),
                "l": float(p["l"]),
                "c": float(p["c"]),
            })
        except (KeyError, TypeError, ValueError):
            continue

    candles.sort(key=lambda x: x["t"])

    if len(candles) < 60:
        raise ValueError("Недостаточно свечей для анализа")

    return float(price), candles, state


def aggregate(candles, seconds):
    result = []
    group = []
    current = None

    for c in candles:
        bucket = c["t"] // seconds

        if current is None:
            current = bucket

        if bucket != current:
            if group:
                result.append({
                    "t": group[0]["t"],
                    "o": group[0]["o"],
                    "h": max(x["h"] for x in group),
                    "l": min(x["l"] for x in group),
                    "c": group[-1]["c"],
                })
            group = []
            current = bucket

        group.append(c)

    if group:
        result.append({
            "t": group[0]["t"],
            "o": group[0]["o"],
            "h": max(x["h"] for x in group),
            "l": min(x["l"] for x in group),
            "c": group[-1]["c"],
        })

    return result


def ema(values, period):
    if len(values) < period:
        return None

    result = sum(values[:period]) / period
    k = 2 / (period + 1)

    for value in values[period:]:
        result = value * k + result * (1 - k)

    return result


def rsi(values, period=14):
    if len(values) <= period:
        return None

    changes = [
        values[i] - values[i - 1]
        for i in range(1, len(values))
    ]

    gains = [max(x, 0) for x in changes[-period:]]
    losses = [max(-x, 0) for x in changes[-period:]]

    avg_gain = sum(gains) / period
    avg_loss = sum(losses) / period

    if avg_loss == 0:
        return 100.0

    rs = avg_gain / avg_loss
    return 100 - (100 / (1 + rs))


def atr(candles, period=14):
    if len(candles) <= period:
        return None

    ranges = []
    for i in range(1, len(candles)):
        c = candles[i]
        prev = candles[i - 1]["c"]

        ranges.append(max(
            c["h"] - c["l"],
            abs(c["h"] - prev),
            abs(c["l"] - prev)
        ))

    return sum(ranges[-period:]) / period


def analyze():
    price, candles, state = get_market()

    m15 = aggregate(candles, 900)
    h1 = aggregate(candles, 3600)

    if len(m15) < 55 or len(h1) < 55:
        raise ValueError("Недостаточно истории M15/H1")

    close15 = [x["c"] for x in m15]
    close1h = [x["c"] for x in h1]

    e20_15 = ema(close15, 20)
    e50_15 = ema(close15, 50)
    e20_1h = ema(close1h, 20)
    e50_1h = ema(close1h, 50)

    r = rsi(close15)
    a = atr(m15)

    if None in (e20_15, e50_15, e20_1h, e50_1h, r, a):
        raise ValueError("Индикаторы пока не рассчитаны")

    if a <= 0:
        raise ValueError("Неверное значение ATR")

    buy = (
        e20_15 > e50_15
        and e20_1h > e50_1h
        and 50 < r < 70
        and price > e20_15
    )

    sell = (
        e20_15 < e50_15
        and e20_1h < e50_1h
        and 30 < r < 50
        and price < e20_15
    )

    if buy:
        direction = "BUY"
        sl = price - 1.5 * a
        risk = price - sl
        tp1 = price + risk
        tp2 = price + 2 * risk
        tp3 = price + 3 * risk

    elif sell:
        direction = "SELL"
        sl = price + 1.5 * a
        risk = sl - price
        tp1 = price - risk
        tp2 = price - 2 * risk
        tp3 = price - 3 * risk

    else:
        direction = "WAIT"
        sl = tp1 = tp2 = tp3 = None

    return {
        "direction": direction,
        "price": price,
        "sl": sl,
        "tp1": tp1,
        "tp2": tp2,
        "tp3": tp3,
        "rsi": r,
        "atr": a,
        "age": state.get("age_seconds"),
        "time": state.get("as_of", "нет данных"),
    }


def signal_text(s):
    text = (
        "🥇 GOLD AI PRO 17.0\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"📡 Источник: XAUS XAU/USD\n"
        f"💰 Цена: {s['price']:.2f}\n"
        f"📊 Анализ: M15 + H1\n"
        f"📈 RSI: {s['rsi']:.1f}\n"
        f"📏 ATR: {s['atr']:.2f}\n"
        f"🕒 Возраст цены: {s['age']} сек.\n"
        "━━━━━━━━━━━━━━━━━━\n"
    )

    if s["direction"] == "WAIT":
        text += (
            "🟡 WAIT — НЕТ ЧЁТКОГО СИГНАЛА\n"
            "Не входить. Ждать подтверждения."
        )
    else:
        text += (
            f"🚦 {s['direction']}\n"
            f"🎯 Entry: {s['price']:.2f}\n"
            f"🛑 SL: {s['sl']:.2f}\n"
            f"✅ TP1: {s['tp1']:.2f}\n"
            f"✅ TP2: {s['tp2']:.2f}\n"
            f"✅ TP3: {s['tp3']:.2f}\n"
            "━━━━━━━━━━━━━━━━━━\n"
            "⚠️ Сначала проверь цену в MT5."
        )

    text += (
        "\n\n⚠️ Справочная цена XAUS, "
        "не точная котировка брокера XAUUSDs."
    )
    return text


async def safe_analyze():
    return await asyncio.to_thread(analyze)


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "🥇 GOLD AI PRO 17.0\n\n"
        "Бесплатный источник: XAUS XAU/USD.\n"
        "Анализ: M15 + H1.\n"
        "Кнопки ниже для работы с ботом.",
        reply_markup=KEYBOARD
    )


async def signal(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("⏳ Проверяю свежую цену и свечи...")
    try:
        s = await safe_analyze()
        await update.message.reply_text(
            signal_text(s),
            reply_markup=KEYBOARD
        )
    except Exception as e:
        logging.exception("Signal error")
        await update.message.reply_text(
            "❌ ДАННЫЕ НЕДОСТУПНЫ\n"
            f"Причина: {str(e)[:250]}\n"
            "Сигнал не выдаю, чтобы не использовать старую цену.",
            reply_markup=KEYBOARD
        )


async def price(update: Update, context: ContextTypes.DEFAULT_TYPE):
    try:
        s = await safe_analyze()
        await update.message.reply_text(
            f"💰 XAU/USD: {s['price']:.2f}\n"
            f"Источник: XAUS\n"
            f"Свежесть: {s['age']} сек.\n"
            f"Время котировки: {s['time']}\n\n"
            "Это не точная цена MT5 XAUUSDs.",
            reply_markup=KEYBOARD
        )
    except Exception as e:
        await update.message.reply_text(
            f"❌ Нет свежей цены: {str(e)[:200]}",
            reply_markup=KEYBOARD
        )


async def impulse(update: Update, context: ContextTypes.DEFAULT_TYPE):
    try:
        s = await safe_analyze()
        if s["atr"] > 0:
            text = (
                "🚀 ИМПУЛЬС ЗОЛОТА\n"
                f"Цена: {s['price']:.2f}\n"
                f"ATR M15: {s['atr']:.2f}\n"
                f"RSI: {s['rsi']:.1f}\n"
                f"Направление: {s['direction']}\n\n"
                "ATR показывает волатильность, "
                "но не предсказывает будущий скачок."
            )
        await update.message.reply_text(text, reply_markup=KEYBOARD)
    except Exception as e:
        await update.message.reply_text(
            f"❌ Нет данных: {str(e)[:200]}",
            reply_markup=KEYBOARD
        )


async def status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    try:
        s = await safe_analyze()
        await update.message.reply_text(
            "🟢 ИСТОЧНИК ДОСТУПЕН\n"
            "Бот: работает\n"
            "Источник: XAUS\n"
            f"Цена: {s['price']:.2f}\n"
            f"Свежесть: {s['age']} сек.\n"
            "Анализ: M15 + H1",
            reply_markup=KEYBOARD
        )
    except Exception as e:
        await update.message.reply_text(
            "🔴 НЕТ СВЕЖИХ ДАННЫХ\n"
            f"{str(e)[:200]}",
            reply_markup=KEYBOARD
        )


async def auto_scan(app):
    while True:
        try:
            s = await safe_analyze()
            direction = s["direction"]

            if direction in ("BUY", "SELL"):
                now = time.time()
                key = direction
                previous = last_alert.get(key, 0)

                if now - previous >= ALERT_COOLDOWN:
                    for chat_id in list(app.bot_data.get("users", set())):
                        try:
                            await app.bot.send_message(
                                chat_id=chat_id,
                                text="🔔 НОВЫЙ СИГНАЛ\n\n" + signal_text(s)
                            )
                        except Exception:
                            logging.exception("Telegram send error")

                    last_alert[key] = now

        except Exception:
            logging.exception("Auto scan failed")

        await asyncio.sleep(SCAN_SECONDS)


async def remember_user(update: Update, context: ContextTypes.DEFAULT_TYPE):
    users = context.application.bot_data.setdefault("users", set())
    users.add(update.effective_chat.id)

    msg = update.message.text.strip().upper()

    if msg == "📊 СИГНАЛ":
        await signal(update, context)
    elif msg == "🚀 ИМПУЛЬС":
        await impulse(update, context)
    elif msg == "💰 ЦЕНА":
        await price(update, context)
    elif msg == "📡 СТАТУС":
        await status(update, context)
    else:
        await update.message.reply_text(
            "Нажми кнопку меню.",
            reply_markup=KEYBOARD
        )


async def post_init(app):
    app.create_task(auto_scan(app))


class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"GOLD AI PRO is running")

    def log_message(self, *args):
        pass


def start_health_server():
    port = int(os.getenv("PORT", "10000"))
    server = HTTPServer(("0.0.0.0", port), HealthHandler)
    server.serve_forever()


def main():
    if not TOKEN:
        raise RuntimeError("Не задан BOT_TOKEN в Environment Render")

    threading.Thread(
        target=start_health_server,
        daemon=True
    ).start()

    app = (
        Application.builder()
        .token(TOKEN)
        .post_init(post_init)
        .build()
    )

    app.add_handler(CommandHandler("start", start))
    app.add_handler(
        MessageHandler(filters.TEXT & ~filters.COMMAND, remember_user)
    )

    logging.info("GOLD AI PRO 17.0 started")
    app.run_polling()


if __name__ == "__main__":
    main()
