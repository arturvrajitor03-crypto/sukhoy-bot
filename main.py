
import os
import time
import asyncio
import logging
import threading
from datetime import datetime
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
# GOLD AI PRO 18.0 ELITE
# FREE XAU/USD SOURCE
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
last_direction = "WAIT"

KEYBOARD = ReplyKeyboardMarkup(
    [
        ["📊 СИГНАЛ", "🚀 ИМПУЛЬС"],
        ["💰 ЦЕНА", "📡 СТАТУС"],
    ],
    resize_keyboard=True
)


# ==================================================
# DATA
# ==================================================

def get_json(url):
    r = requests.get(
        url,
        timeout=20,
        headers={"User-Agent": "GOLD-AI-PRO/18.0"}
    )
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
        raise ValueError("Нет цены или свечей")

    if state.get("status") != "fresh":
        raise ValueError("Цена не свежая")

    age = state.get("age_seconds")

    if age is None or age > 180:
        raise ValueError("Цена старше 3 минут")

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
        except Exception:
            continue

    candles.sort(key=lambda x: x["t"])

    if len(candles) < 100:
        raise ValueError("Недостаточно свечей")

    return float(price), candles, state


# ==================================================
# TIMEFRAMES
# ==================================================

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


# ==================================================
# INDICATORS
# ==================================================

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


# ==================================================
# ANALYSIS 18.0
# ==================================================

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

    if None in (
        e20_15,
        e50_15,
        e20_1h,
        e50_1h,
        r,
        a
    ):
        raise ValueError("Ошибка индикаторов")

    if a <= 0:
        raise ValueError("ATR неправильный")

    buy_score = 0
    sell_score = 0

    reasons_buy = []
    reasons_sell = []

    # M15 TREND

    if e20_15 > e50_15:
        buy_score += 1
        reasons_buy.append("Тренд M15 вверх")

    elif e20_15 < e50_15:
        sell_score += 1
        reasons_sell.append("Тренд M15 вниз")

    # H1 TREND

    if e20_1h > e50_1h:
        buy_score += 1
        reasons_buy.append("Тренд H1 вверх")

    elif e20_1h < e50_1h:
        sell_score += 1
        reasons_sell.append("Тренд H1 вниз")

    # PRICE

    if price > e20_15:
        buy_score += 1
        reasons_buy.append("Цена выше EMA20")

    elif price < e20_15:
        sell_score += 1
        reasons_sell.append("Цена ниже EMA20")

    # RSI

    if 45 <= r <= 68:
        buy_score += 1
        reasons_buy.append("RSI подтверждает BUY")

    if 32 <= r <= 55:
        sell_score += 1
        reasons_sell.append("RSI подтверждает SELL")

    # MOMENTUM

    if close15[-1] > close15[-2]:
        buy_score += 1
        reasons_buy.append("Последняя свеча вверх")

    elif close15[-1] < close15[-2]:
        sell_score += 1
        reasons_sell.append("Последняя свеча вниз")

    # SIGNAL

    if buy_score >= 4 and buy_score > sell_score:

        direction = "BUY"

    elif sell_score >= 4 and sell_score > buy_score:

        direction = "SELL"

    else:

        direction = "WAIT"

    # SL / TP

    if direction == "BUY":

        sl = price - 1.5 * a
        risk = price - sl

        tp1 = price + risk
        tp2 = price + risk * 2
        tp3 = price + risk * 3

        reasons = reasons_buy

    elif direction == "SELL":

        sl = price + 1.5 * a
        risk = sl - price

        tp1 = price - risk
        tp2 = price - risk * 2
        tp3 = price - risk * 3

        reasons = reasons_sell

    else:

        sl = None
        tp1 = None
        tp2 = None
        tp3 = None

        reasons = [
            f"BUY: {buy_score}/5",
            f"SELL: {sell_score}/5",
            "Нет достаточного подтверждения"
        ]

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
        "buy_score": buy_score,
        "sell_score": sell_score,
        "reasons": reasons,
    }


# ==================================================
# SIGNAL MESSAGE
# ==================================================

def signal_text(s):

    text = (
        "🥇 GOLD AI PRO 18.0 ELITE\n"
        "━━━━━━━━━━━━━━━━━━\n"
        "📡 Источник: XAUS XAU/USD\n"
        f"💰 Цена: {s['price']:.2f}\n"
        "📊 Анализ: M15 + H1\n"
        f"📈 RSI: {s['rsi']:.1f}\n"
        f"📏 ATR: {s['atr']:.2f}\n"
        f"🕒 Свежесть: {s['age']} сек.\n"
        f"🟢 BUY score: {s['buy_score']}/5\n"
        f"🔴 SELL score: {s['sell_score']}/5\n"
        "━━━━━━━━━━━━━━━━━━\n"
    )

    if s["direction"] == "WAIT":

        text += (
            "🟡 WAIT — ОЖИДАНИЕ\n"
            "Нет достаточного подтверждения.\n"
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
        )

    text += "\n📋 ПРИЧИНЫ:\n"

    for reason in s["reasons"]:
        text += "• " + reason + "\n"

    text += (
        "\n⚠️ Цена XAUS, не точная котировка "
        "брокера XAUUSDs в MT5."
    )

    return text


# ==================================================
# ASYNC
# ==================================================

async def safe_analyze():

    return await asyncio.to_thread(analyze)


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):

    users = context.application.bot_data.setdefault("users", set())

    users.add(update.effective_chat.id)

    await update.message.reply_text(
        "🥇 GOLD AI PRO 18.0 ELITE\n\n"
        "Бесплатный анализ золота.\n"
        "M15 + H1\n"
        "Автопроверка каждые 60 секунд.\n"
        "BUY / SELL / WAIT\n\n"
        "Нажми кнопку СИГНАЛ.",
        reply_markup=KEYBOARD
    )


# ==================================================
# SIGNAL
# ==================================================

async def signal(update: Update, context: ContextTypes.DEFAULT_TYPE):

    await update.message.reply_text("⏳ Анализ рынка...")

    try:

        s = await safe_analyze()

        await update.message.reply_text(
            signal_text(s),
            reply_markup=KEYBOARD
        )

    except Exception as e:

        logging.exception("Signal error")

        await update.message.reply_text(
            "❌ НЕТ СВЕЖИХ ДАННЫХ\n"
            f"Причина: {str(e)[:250]}\n"
            "Сигнал не выдаю.",
            reply_markup=KEYBOARD
        )


# ==================================================
# PRICE
# ==================================================

async def price(update: Update, context: ContextTypes.DEFAULT_TYPE):

    try:

        s = await safe_analyze()

        await update.message.reply_text(
            "💰 ЦЕНА ЗОЛОТА\n"
            f"Цена: {s['price']:.2f}\n"
            f"Свежесть: {s['age']} сек.\n"
            f"Время: {s['time']}\n"
            "Источник: XAUS\n\n"
            "Не точная котировка MT5 XAUUSDs.",
            reply_markup=KEYBOARD
        )

    except Exception as e:

        await update.message.reply_text(
            f"❌ Нет свежей цены: {str(e)[:200]}",
            reply_markup=KEYBOARD
        )


# ==================================================
# IMPULSE
# ==================================================

async def impulse(update: Update, context: ContextTypes.DEFAULT_TYPE):

    try:

        s = await safe_analyze()

        text = (
            "🚀 ИМПУЛЬС ЗОЛОТА\n"
            "━━━━━━━━━━━━━━━━━━\n"
            f"💰 Цена: {s['price']:.2f}\n"
            f"📏 ATR M15: {s['atr']:.2f}\n"
            f"📈 RSI: {s['rsi']:.1f}\n"
            f"📊 BUY score: {s['buy_score']}/5\n"
            f"📊 SELL score: {s['sell_score']}/5\n"
            f"Направление: {s['direction']}\n\n"
            "ATR показывает волатильность, "
            "но не предсказывает будущий скачок."
        )

        await update.message.reply_text(
            text,
            reply_markup=KEYBOARD
        )

    except Exception as e:

        await update.message.reply_text(
            f"❌ Нет данных: {str(e)[:200]}",
            reply_markup=KEYBOARD
        )


# ==================================================
# STATUS
# ==================================================

async def status(update: Update, context: ContextTypes.DEFAULT_TYPE):

    try:

        s = await safe_analyze()

        await update.message.reply_text(
            "🟢 ИСТОЧНИК ДОСТУПЕН\n"
            "━━━━━━━━━━━━━━━━━━\n"
            "Бот: работает\n"
            "Источник: XAUS\n"
            "Анализ: M15 + H1\n"
            f"Цена: {s['price']:.2f}\n"
            f"Свежесть: {s['age']} сек.\n"
            f"Сигнал: {s['direction']}\n"
            "Проверка: 60 сек.",
            reply_markup=KEYBOARD
        )

    except Exception as e:

        await update.message.reply_text(
            "🔴 НЕТ СВЕЖИХ ДАННЫХ\n"
            f"{str(e)[:200]}",
            reply_markup=KEYBOARD
        )


# ==================================================
# AUTO SCAN
# ==================================================

async def auto_scan(app):

    global last_direction

    while True:

        try:

            s = await safe_analyze()

            direction = s["direction"]

            now = time.time()

            if direction in ("BUY", "SELL"):

                previous = last_alert.get(direction, 0)

                if now - previous >= ALERT_COOLDOWN:

                    users = app.bot_data.get("users", set())

                    for chat_id in list(users):

                        try:

                            await app.bot.send_message(
                                chat_id=chat_id,
                                text="🔔 АВТОСИГНАЛ GOLD AI PRO\n\n"
                                     + signal_text(s)
                            )

                        except Exception:

                            logging.exception(
                                "Telegram send error"
                            )

                    last_alert[direction] = now

            if direction != last_direction:

                logging.info(
                    "Signal changed: %s -> %s",
                    last_direction,
                    direction
                )

                last_direction = direction

        except Exception:

            logging.exception("Auto scan failed")

        await asyncio.sleep(SCAN_SECONDS)


# ==================================================
# BUTTONS
# ==================================================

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


# ==================================================
# START AUTO
# ==================================================

async def post_init(app):

    app.create_task(auto_scan(app))


# ==================================================
# RENDER HEALTH SERVER
# ==================================================

class HealthHandler(BaseHTTPRequestHandler):

    def do_GET(self):

        self.send_response(200)

        self.end_headers()

        self.wfile.write(
            b"GOLD AI PRO 18.0 is running"
        )

    def log_message(self, *args):

        pass


def start_health_server():

    port = int(os.getenv("PORT", "10000"))

    server = HTTPServer(
        ("0.0.0.0", port),
        HealthHandler
    )

    server.serve_forever()


# ==================================================
# MAIN
# ==================================================

def main():

    if not TOKEN:

        raise RuntimeError(
            "Не задан BOT_TOKEN в Environment Render"
        )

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

    app.add_handler(
        CommandHandler("start", start)
    )

    app.add_handler(
        MessageHandler(
            filters.TEXT & ~filters.COMMAND,
            remember_user
        )
    )

    logging.info(
        "GOLD AI PRO 18.0 ELITE STARTED"
    )

    app.run_polling()


if __name__ == "__main__":

    main()
