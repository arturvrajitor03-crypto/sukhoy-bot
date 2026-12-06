
import os
import io
import time
import math
import asyncio
import logging
import threading
import xml.etree.ElementTree as ET
from http.server import BaseHTTPRequestHandler, HTTPServer

import requests
import pandas as pd
from PIL import Image, ImageDraw, ImageFont

from telegram import Update
from telegram.ext import (
    Application,
    CommandHandler,
    ContextTypes,
)

# =========================================================
# GOLD AI PRO 7.5 — FREE ELITE
# =========================================================

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()

# GC=F — золотые фьючерсы COMEX, не котировка XAUUSD.s
SYMBOL = "GC=F"
SOURCE_NAME = "YAHOO FINANCE — COMEX GOLD FUTURES GC=F"

AUTO_ALERTS = True
SCAN_INTERVAL = 300
NEWS_INTERVAL = 1800
MIN_SIGNAL_STRENGTH = 70

CHAT_IDS = set()

LAST_SIGNAL_KEY = ""
LAST_IMPULSE_KEY = ""
LAST_NEWS_LINK = ""

logging.basicConfig(
    format="%(asctime)s | %(levelname)s | %(message)s",
    level=logging.INFO,
)

log = logging.getLogger("GOLD_AI_PRO")

# =========================================================
# RENDER HEALTH SERVER
# =========================================================

class HealthHandler(BaseHTTPRequestHandler):

    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-type", "text/plain")
        self.end_headers()
        self.wfile.write(b"GOLD AI PRO 7.5 ONLINE")

    def log_message(self, *args):
        pass


def start_health_server():
    port = int(os.environ.get("PORT", "10000"))
    server = HTTPServer(("0.0.0.0", port), HealthHandler)
    server.serve_forever()


threading.Thread(
    target=start_health_server,
    daemon=True
).start()

# =========================================================
# YAHOO FINANCE — FALLBACK BETWEEN QUERY SERVERS
# =========================================================

def download_candles(interval, period):

    servers = [
        "https://query1.finance.yahoo.com",
        "https://query2.finance.yahoo.com",
    ]

    params = {
        "interval": interval,
        "range": period,
        "includePrePost": "true",
    }

    headers = {
        "User-Agent": "Mozilla/5.0"
    }

    last_error = None

    for server in servers:

        url = f"{server}/v8/finance/chart/{SYMBOL}"

        try:
            response = requests.get(
                url,
                params=params,
                headers=headers,
                timeout=20
            )

            response.raise_for_status()

            data = response.json()

            chart = data.get("chart", {})
            errors = chart.get("error")

            if errors:
                raise ValueError(str(errors))

            result = chart.get("result")

            if not result:
                raise ValueError("Yahoo не вернул рыночные данные")

            item = result[0]
            timestamps = item.get("timestamp", [])

            quotes = item["indicators"]["quote"][0]

            if not timestamps:
                raise ValueError("Нет временных меток свечей")

            df = pd.DataFrame({
                "time": pd.to_datetime(
                    timestamps,
                    unit="s",
                    utc=True
                ),
                "open": quotes.get("open"),
                "high": quotes.get("high"),
                "low": quotes.get("low"),
                "close": quotes.get("close"),
                "volume": quotes.get("volume"),
            })

            df = df.dropna(
                subset=["open", "high", "low", "close"]
            )

            df = df.sort_values("time").reset_index(drop=True)

            if len(df) < 210:
                raise ValueError(
                    f"Недостаточно свечей: {len(df)}"
                )

            return df

        except Exception as e:
            last_error = e
            log.warning(
                "Yahoo server %s failed: %s",
                server,
                str(e)
            )

    raise RuntimeError(
        f"Не удалось получить данные GC=F: {last_error}"
    )


# =========================================================
# INDICATORS
# =========================================================

def calculate_indicators(df):

    df = df.copy()

    close = df["close"]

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

    rs = avg_gain / avg_loss.replace(0, float("nan"))

    df["rsi"] = 100 - (100 / (1 + rs))

    df["rsi"] = df["rsi"].fillna(50)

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

    previous_close = close.shift(1)

    tr1 = df["high"] - df["low"]
    tr2 = (df["high"] - previous_close).abs()
    tr3 = (df["low"] - previous_close).abs()

    df["tr"] = pd.concat(
        [tr1, tr2, tr3],
        axis=1
    ).max(axis=1)

    df["atr"] = df["tr"].ewm(
        alpha=1 / 14,
        adjust=False
    ).mean()

    return df


# =========================================================
# TIMEFRAME ANALYSIS
# =========================================================

def get_timeframe_data(interval, period, max_age_minutes):

    df = download_candles(interval, period)

    df = calculate_indicators(df)

    # Анализируем только закрытую свечу
    row = df.iloc[-2]

    interval_seconds = {
        "5m": 300,
        "15m": 900,
        "1h": 3600,
    }[interval]

    candle_end = row["time"].timestamp() + interval_seconds

    age_minutes = (time.time() - candle_end) / 60

    if age_minutes < -2:
        raise ValueError("Некорректное время свечи")

    if age_minutes > max_age_minutes:
        raise ValueError(
            f"Данные {interval} устарели: "
            f"{age_minutes:.0f} минут"
        )

    price = float(row["close"])
    rsi = float(row["rsi"])
    atr = float(row["atr"])

    buy_score = 0
    sell_score = 0

    if price > row["ema20"]:
        buy_score += 1
    else:
        sell_score += 1

    if row["ema20"] > row["ema50"]:
        buy_score += 1
    else:
        sell_score += 1

    if row["ema50"] > row["ema200"]:
        buy_score += 1
    else:
        sell_score += 1

    if rsi > 52:
        buy_score += 1
    elif rsi < 48:
        sell_score += 1

    if row["macd"] > row["macd_signal"]:
        buy_score += 1
    else:
        sell_score += 1

    if buy_score >= sell_score + 2:
        direction = "BUY"

    elif sell_score >= buy_score + 2:
        direction = "SELL"

    else:
        direction = "WAIT"

    strength = int(
        max(buy_score, sell_score) / 5 * 100
    )

    return {
        "price": price,
        "rsi": rsi,
        "atr": atr,
        "direction": direction,
        "strength": strength,
        "age": age_minutes,
        "time": row["time"].strftime("%d.%m %H:%M UTC"),
    }


# =========================================================
# MAIN SIGNAL
# =========================================================

def analyze_market():

    m5 = get_timeframe_data("5m", "5d", 25)
    m15 = get_timeframe_data("15m", "10d", 45)
    h1 = get_timeframe_data("1h", "3mo", 180)

    directions = [
        m5["direction"],
        m15["direction"],
        h1["direction"],
    ]

    direction = "WAIT"

    if directions == ["BUY", "BUY", "BUY"]:
        direction = "BUY"

    elif directions == ["SELL", "SELL", "SELL"]:
        direction = "SELL"

    strength = min(
        m5["strength"],
        m15["strength"],
        h1["strength"]
    )

    if strength < MIN_SIGNAL_STRENGTH:
        direction = "WAIT"

    price = m15["price"]
    atr = m15["atr"]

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
        "direction": direction,
        "strength": strength,
        "price": price,
        "entry": entry,
        "sl": sl,
        "tp1": tp1,
        "tp2": tp2,
        "tp3": tp3,
        "atr": atr,
        "m5": m5,
        "m15": m15,
        "h1": h1,
    }


# =========================================================
# LARGE IMAGE CARDS
# =========================================================

def get_font(size):

    paths = [
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/liberation2/LiberationSans-Bold.ttf",
    ]

    for path in paths:
        try:
            return ImageFont.truetype(path, size)
        except Exception:
            continue

    return ImageFont.load_default()


def create_card(title, lines, color):

    width = 1080
    height = max(950, 250 + len(lines) * 85)

    image = Image.new(
        "RGB",
        (width, height),
        (9, 15, 28)
    )

    draw = ImageDraw.Draw(image)

    draw.rounded_rectangle(
        (30, 30, width - 30, height - 30),
        radius=35,
        fill=(17, 27, 45),
        outline=color,
        width=5
    )

    draw.text(
        (70, 75),
        title,
        font=get_font(58),
        fill=color
    )

    y = 185

    for line in lines:

        draw.text(
            (70, y),
            line,
            font=get_font(34),
            fill=(245, 247, 255)
        )

        y += 78

    draw.text(
        (70, height - 110),
        "GOLD AI PRO 7.5 ELITE",
        font=get_font(28),
        fill=(150, 170, 195)
    )

    output = io.BytesIO()

    image.save(output, format="PNG")

    output.seek(0)

    return output


async def send_card(bot, chat_id, title, lines, color):

    photo = create_card(title, lines, color)

    await bot.send_photo(
        chat_id=chat_id,
        photo=photo
    )


# =========================================================
# SEND SIGNAL
# =========================================================

async def send_signal(bot, chat_id):

    try:

        data = await asyncio.to_thread(analyze_market)

        direction = data["direction"]

        if direction == "BUY":

            title = "🟢 BUY — ПОКУПКА"
            color = (0, 220, 120)

        elif direction == "SELL":

            title = "🔴 SELL — ПРОДАЖА"
            color = (245, 65, 75)

        else:

            title = "🟡 WAIT — ОЖИДАНИЕ"
            color = (245, 190, 50)

        lines = [
            "━━━━━━━━━━━━━━━━━━━━",
            f"💰 ЦЕНА: {data['price']:.2f}",
            f"🎯 СИЛА МОДЕЛИ: {data['strength']}/100",
            f"📊 ATR M15: {data['atr']:.2f}",
            "━━━━━━━━━━━━━━━━━━━━",
            f"📍 ENTRY: {data['entry']:.2f}",
        ]

        if direction != "WAIT":

            lines += [
                f"🛑 STOP LOSS: {data['sl']:.2f}",
                f"🥇 TAKE PROFIT 1: {data['tp1']:.2f}",
                f"🥈 TAKE PROFIT 2: {data['tp2']:.2f}",
                f"🥉 TAKE PROFIT 3: {data['tp3']:.2f}",
            ]

        else:

            lines += [
                "⛔ НЕТ ПОДТВЕРЖДЕНИЯ",
                "НЕ ОТКРЫВАТЬ СДЕЛКУ",
            ]

        lines += [
            "━━━━━━━━━━━━━━━━━━━━",
            f"M5: {data['m5']['direction']} | RSI {data['m5']['rsi']:.1f}",
            f"M15: {data['m15']['direction']} | RSI {data['m15']['rsi']:.1f}",
            f"H1: {data['h1']['direction']} | RSI {data['h1']['rsi']:.1f}",
            "━━━━━━━━━━━━━━━━━━━━",
            "📡 ИСТОЧНИК: GC=F COMEX",
            "⚠️ НЕ ТОЧНАЯ КОТИРОВКА XAUUSD.s",
            "⚠️ НЕ ГАРАНТИЯ ПРИБЫЛИ",
        ]

        await send_card(
            bot,
            chat_id,
            title,
            lines,
            color
        )

    except Exception as e:

        log.exception("Signal error")

        await bot.send_message(
            chat_id=chat_id,
            text=(
                "🟡 GOLD AI PRO — WAIT\n\n"
                "❌ НЕТ НАДЁЖНЫХ ДАННЫХ\n\n"
                f"Причина: {str(e)[:350]}\n\n"
                "Новый сигнал будет после проверки данных."
            )
        )


# =========================================================
# NEWS
# =========================================================

def get_gold_news():

    url = (
        "https://news.google.com/rss/search?"
        "q=gold+XAUUSD+Federal+Reserve+inflation"
        "&hl=en-US&gl=US&ceid=US:en"
    )

    response = requests.get(
        url,
        headers={"User-Agent": "Mozilla/5.0"},
        timeout=20
    )

    response.raise_for_status()

    root = ET.fromstring(response.content)

    items = root.findall(".//item")

    news = []

    for item in items[:8]:

        title = item.findtext("title", "")
        link = item.findtext("link", "")
        pubdate = item.findtext("pubDate", "")

        if title:

            news.append({
                "title": title,
                "link": link,
                "date": pubdate,
            })

    return news


async def send_news(bot, chat_id):

    try:

        news = await asyncio.to_thread(get_gold_news)

        if not news:

            await bot.send_message(
                chat_id=chat_id,
                text="📰 НОВОСТИ: материалов пока нет."
            )

            return

        message = (
            "📰 GOLD AI PRO — NEWS CENTER\n"
            "━━━━━━━━━━━━━━━━━━━━\n\n"
        )

        for i, item in enumerate(news[:6], 1):

            message += (
                f"🔹 НОВОСТЬ {i}\n"
                f"{item['title']}\n"
                f"🕒 {item['date']}\n"
                f"🔗 {item['link']}\n\n"
            )

        message += (
            "━━━━━━━━━━━━━━━━━━━━\n"
            "⚠️ Новости сами по себе не являются сигналом."
        )

        await bot.send_message(
            chat_id=chat_id,
            text=message,
            disable_web_page_preview=True
        )

    except Exception as e:

        log.exception("News error")

        await bot.send_message(
            chat_id=chat_id,
            text=f"📰 Ошибка новостей: {str(e)[:250]}"
        )


# =========================================================
# BIG IMPULSE
# =========================================================

def detect_impulse():

    df = download_candles("5m", "5d")

    df = calculate_indicators(df)

    candle = df.iloc[-2]
    previous = df.iloc[-3]

    price = float(candle["close"])

    movement = price - float(previous["close"])

    candle_range = (
        float(candle["high"]) -
        float(candle["low"])
    )

    atr = float(candle["atr"])

    if not atr or math.isnan(atr):
        raise ValueError("ATR недоступен")

    strength = candle_range / atr

    if strength < 1.5:
        return None

    direction = (
        "ВВЕРХ 📈"
        if movement > 0
        else "ВНИЗ 📉"
    )

    return {
        "price": price,
        "direction": direction,
        "strength": strength,
        "movement": movement,
        "time": candle["time"].strftime("%d.%m %H:%M UTC"),
    }


async def send_impulse(bot, chat_id):

    try:

        data = await asyncio.to_thread(detect_impulse)

        if data is None:

            await bot.send_message(
                chat_id=chat_id,
                text=(
                    "⚡ BIG IMPULSE SCANNER\n\n"
                    "🟡 СИЛЬНОГО ИМПУЛЬСА НЕТ\n"
                    "ПРОДОЛЖАЮ НАБЛЮДЕНИЕ."
                )
            )

            return

        lines = [
            "━━━━━━━━━━━━━━━━━━━━",
            f"🚀 ДВИЖЕНИЕ: {data['direction']}",
            f"💰 ЦЕНА: {data['price']:.2f}",
            f"📊 СИЛА: {data['strength']:.2f} ATR",
            f"📈 ИЗМЕНЕНИЕ: {data['movement']:.2f}",
            f"🕒 ВРЕМЯ: {data['time']}",
            "━━━━━━━━━━━━━━━━━━━━",
            "⚠️ ИМПУЛЬС НЕ ГАРАНТИРУЕТ",
            "ПРОДОЛЖЕНИЕ ДВИЖЕНИЯ.",
        ]

        await send_card(
            bot,
            chat_id,
            "⚡ BIG IMPULSE",
            lines,
            (255, 170, 35)
        )

    except Exception as e:

        log.exception("Impulse error")

        await bot.send_message(
            chat_id=chat_id,
            text=f"⚡ IMPULSE: данные недоступны. {str(e)[:250]}"
        )


# =========================================================
# AUTOMATIC JOBS
# =========================================================

async def auto_signal_job(context):

    global LAST_SIGNAL_KEY

    if not AUTO_ALERTS:
        return

    try:

        data = await asyncio.to_thread(analyze_market)

        if data["direction"] == "WAIT":
            return

        key = (
            data["direction"],
            data["m15"]["time"]
        )

        if key == LAST_SIGNAL_KEY:
            return

        LAST_SIGNAL_KEY = key

        for chat_id in list(CHAT_IDS):

            await send_signal(
                context.bot,
                chat_id
            )

    except Exception:

        log.exception("Automatic signal error")


async def auto_news_job(context):

    global LAST_NEWS_LINK

    if not AUTO_ALERTS:
        return

    try:

        news = await asyncio.to_thread(get_gold_news)

        if not news:
            return

        latest = news[0]

        if latest["link"] == LAST_NEWS_LINK:
            return

        LAST_NEWS_LINK = latest["link"]

        for chat_id in list(CHAT_IDS):

            await context.bot.send_message(
                chat_id=chat_id,
                text=(
                    "📰 GOLD AI PRO — НОВАЯ НОВОСТЬ\n\n"
                    f"{latest['title']}\n\n"
                    f"{latest['date']}\n"
                    f"{latest['link']}\n\n"
                    "⚠️ Это новость, не торговый сигнал."
                ),
                disable_web_page_preview=True
            )

    except Exception:

        log.exception("Automatic news error")


async def auto_impulse_job(context):

    global LAST_IMPULSE_KEY

    if not AUTO_ALERTS:
        return

    try:

        data = await asyncio.to_thread(detect_impulse)

        if data is None:
            return

        key = data["time"]

        if key == LAST_IMPULSE_KEY:
            return

        LAST_IMPULSE_KEY = key

        for chat_id in list(CHAT_IDS):

            await send_impulse(
                context.bot,
                chat_id
            )

    except Exception:

        log.exception("Automatic impulse error")


# =========================================================
# TELEGRAM COMMANDS
# =========================================================

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):

    CHAT_IDS.add(update.effective_chat.id)

    message = (
        "🥇 GOLD AI PRO 7.5 ELITE\n"
        "━━━━━━━━━━━━━━━━━━━━\n\n"
        "🟢 БОТ ЗАПУЩЕН\n"
        "📡 МОНИТОРИНГ ЗОЛОТА\n"
        "⏱ ПРОВЕРКА КАЖДЫЕ 5 МИНУТ\n\n"
        "📊 /signal — ТОРГОВЫЙ АНАЛИЗ\n"
        "📰 /news — НОВОСТИ ЗОЛОТА\n"
        "⚡ /impulse — БОЛЬШОЙ ИМПУЛЬС\n"
        "📡 /status — СОСТОЯНИЕ БОТА\n"
        "🔔 /auto_on — ВКЛЮЧИТЬ АВТОСИГНАЛЫ\n"
        "🔕 /auto_off — ВЫКЛЮЧИТЬ АВТОСИГНАЛЫ\n"
        "❓ /help — ПОМОЩЬ\n\n"
        "ИСТОЧНИК: GC=F COMEX\n"
        "⚠️ Это не точная цена XAUUSD.s."
    )

    await update.message.reply_text(message)


async def signal_command(update, context):

    CHAT_IDS.add(update.effective_chat.id)

    await update.message.reply_text(
        "🔍 GOLD AI PRO: ПРОВЕРЯЮ M5 / M15 / H1..."
    )

    await send_signal(
        context.bot,
        update.effective_chat.id
    )


async def news_command(update, context):

    CHAT_IDS.add(update.effective_chat.id)

    await update.message.reply_text(
        "📰 ЗАГРУЖАЮ ПОСЛЕДНИЕ НОВОСТИ..."
    )

    await send_news(
        context.bot,
        update.effective_chat.id
    )


async def impulse_command(update, context):

    CHAT_IDS.add(update.effective_chat.id)

    await update.message.reply_text(
        "⚡ ПРОВЕРЯЮ СИЛУ ДВИЖЕНИЯ..."
    )

    await send_impulse(
        context.bot,
        update.effective_chat.id
    )


async def status_command(update, context):

    message = (
        "🥇 GOLD AI PRO 7.5 STATUS\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "🟢 TELEGRAM: ONLINE\n"
        f"📡 SOURCE: {SYMBOL}\n"
        f"🔔 AUTO ALERTS: {'ON' if AUTO_ALERTS else 'OFF'}\n"
        f"👥 CHATS: {len(CHAT_IDS)}\n"
        f"⏱ SCAN: {SCAN_INTERVAL} SEC\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "ℹ️ Доступность свечей проверяется отдельно."
    )

    await update.message.reply_text(message)


async def auto_on(update, context):

    global AUTO_ALERTS

    AUTO_ALERTS = True

    CHAT_IDS.add(update.effective_chat.id)

    await update.message.reply_text(
        "🔔 АВТОМАТИЧЕСКИЕ УВЕДОМЛЕНИЯ ВКЛЮЧЕНЫ"
    )


async def auto_off(update, context):

    global AUTO_ALERTS

    AUTO_ALERTS = False

    await update.message.reply_text(
        "🔕 АВТОМАТИЧЕСКИЕ УВЕДОМЛЕНИЯ ВЫКЛЮЧЕНЫ"
    )


async def help_command(update, context):

    await update.message.reply_text(
        "🥇 GOLD AI PRO — HELP\n\n"
        "/start — запуск\n"
        "/signal — BUY / SELL / WAIT\n"
        "/news — новости золота\n"
        "/impulse — импульс рынка\n"
        "/status — состояние бота\n"
        "/auto_on — включить уведомления\n"
        "/auto_off — выключить уведомления\n\n"
        "Анализ использует закрытые свечи M5, M15 и H1."
    )


# =========================================================
# START
# =========================================================

def main():

    if not BOT_TOKEN:
        raise RuntimeError(
            "BOT_TOKEN не найден в Environment Render"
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
        CommandHandler("signal", signal_command)
    )

    application.add_handler(
        CommandHandler("news", news_command)
    )

    application.add_handler(
        CommandHandler("impulse", impulse_command)
    )

    application.add_handler(
        CommandHandler("status", status_command)
    )

    application.add_handler(
        CommandHandler("auto_on", auto_on)
    )

    application.add_handler(
        CommandHandler("auto_off", auto_off)
    )

    application.add_handler(
        CommandHandler("help", help_command)
    )

    if application.job_queue is None:
        raise RuntimeError(
            "JobQueue не установлен. Проверь requirements.txt"
        )

    application.job_queue.run_repeating(
        auto_signal_job,
        interval=SCAN_INTERVAL,
        first=30
    )

    application.job_queue.run_repeating(
        auto_news_job,
        interval=NEWS_INTERVAL,
        first=60
    )

    application.job_queue.run_repeating(
        auto_impulse_job,
        interval=SCAN_INTERVAL,
        first=90
    )

    log.info(
        "GOLD AI PRO 7.5 ELITE STARTED | SYMBOL=%s",
        SYMBOL
    )

    application.run_polling(
        drop_pending_updates=True
    )


if __name__ == "__main__":
    main()
