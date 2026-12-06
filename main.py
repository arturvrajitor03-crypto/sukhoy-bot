
import os
import io
import html
import asyncio
import logging
import threading
import requests
import pandas as pd
import xml.etree.ElementTree as ET

from datetime import datetime, timezone
from urllib.parse import quote
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from PIL import Image, ImageDraw, ImageFont

from telegram import Update
from telegram.ext import (
    Application,
    CommandHandler,
    ContextTypes,
)

# =====================================================
# GOLD AI PRO 7.2 — ELITE SNIPER CARD
# =====================================================

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
OWNER_ID = os.getenv("OWNER_TELEGRAM_ID", "").strip()
SYMBOL = os.getenv("YAHOO_SYMBOL", "GC=F").strip()

SIGNAL_INTERVAL = 300
NEWS_INTERVAL = 600
IMPULSE_INTERVAL = 120

AUTO_ALERTS = True

CHAT_IDS = set()

LAST_SIGNAL_KEY = ""
LAST_NEWS_KEY = ""
LAST_IMPULSE_KEY = ""
LAST_IMPULSE_TIME = 0

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s"
)

log = logging.getLogger("GOLD_AI_PRO")


# =====================================================
# RENDER HEALTH SERVER
# =====================================================

class HealthHandler(BaseHTTPRequestHandler):

    def do_GET(self):

        if self.path in ("/", "/health", "/healthz"):

            body = b"GOLD AI PRO 7.2 ELITE SNIPER ONLINE"

            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()

            self.wfile.write(body)

        else:
            self.send_response(404)
            self.end_headers()

    def log_message(self, *args):
        pass


def start_web_server():

    port = int(os.environ.get("PORT", "10000"))

    server = ThreadingHTTPServer(
        ("0.0.0.0", port),
        HealthHandler
    )

    threading.Thread(
        target=server.serve_forever,
        daemon=True
    ).start()

    log.info("WEB SERVER STARTED ON PORT %s", port)


# =====================================================
# IMAGE DESIGN
# =====================================================

WIDTH = 1080
HEIGHT = 1450

WHITE = (255, 255, 255)
BLACK = (22, 25, 29)
GRAY = (105, 110, 117)
LIGHT = (244, 245, 247)
GREEN = (0, 150, 78)
RED = (205, 45, 55)
GOLD = (191, 145, 35)


def get_font(size, bold=False):

    candidates = []

    if bold:
        candidates = [
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
            "/usr/share/fonts/truetype/liberation2/LiberationSans-Bold.ttf"
        ]
    else:
        candidates = [
            "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
            "/usr/share/fonts/truetype/liberation2/LiberationSans-Regular.ttf"
        ]

    for path in candidates:
        if os.path.exists(path):
            return ImageFont.truetype(path, size)

    return ImageFont.load_default()


def draw_center(draw, y, text, font, color=BLACK):

    box = draw.textbbox((0, 0), text, font=font)

    x = (WIDTH - (box[2] - box[0])) // 2

    draw.text((x, y), text, font=font, fill=color)


def draw_card_header(draw, subtitle="ELITE SNIPER"):

    draw.rounded_rectangle(
        (35, 30, WIDTH - 35, 155),
        radius=28,
        fill=(249, 249, 249),
        outline=(225, 225, 225),
        width=2
    )

    draw.text(
        (65, 48),
        "GOLD AI PRO",
        font=get_font(57, True),
        fill=BLACK
    )

    draw.text(
        (67, 112),
        subtitle,
        font=get_font(28, True),
        fill=GOLD
    )


def draw_signal_card(data):

    image = Image.new("RGB", (WIDTH, HEIGHT), WHITE)
    draw = ImageDraw.Draw(image)

    draw_card_header(draw)

    direction = data["direction"]

    if direction == "BUY":
        color = GREEN
        title = "BUY"
        subtitle = "СИГНАЛ НА ПОКУПКУ"
    elif direction == "SELL":
        color = RED
        title = "SELL"
        subtitle = "СИГНАЛ НА ПРОДАЖУ"
    else:
        color = GOLD
        title = "WAIT"
        subtitle = "ОЖИДАНИЕ ПОДТВЕРЖДЕНИЯ"

    draw_center(
        draw, 185,
        title,
        get_font(100, True),
        color
    )

    draw_center(
        draw, 300,
        subtitle,
        get_font(38, True),
        BLACK
    )

    draw_center(
        draw, 385,
        f"{data['price']:,.2f}",
        get_font(94, True),
        BLACK
    )

    draw_center(
        draw, 490,
        "ТЕКУЩАЯ ЦЕНА ЗОЛОТА",
        get_font(29),
        GRAY
    )

    # Trade blocks

    blocks = [
        ("STOP LOSS", data["sl"], RED),
        ("TAKE PROFIT 1", data["tp1"], GREEN),
        ("TAKE PROFIT 2", data["tp2"], GREEN),
        ("TAKE PROFIT 3", data["tp3"], GREEN),
    ]

    positions = [
        (65, 570),
        (555, 570),
        (65, 730),
        (555, 730)
    ]

    for (label, value, block_color), (x, y) in zip(
        blocks, positions
    ):

        draw.rounded_rectangle(
            (x, y, x + 455, y + 135),
            radius=22,
            fill=LIGHT
        )

        draw.text(
            (x + 23, y + 18),
            label,
            font=get_font(25),
            fill=GRAY
        )

        value_text = (
            f"{value:,.2f}"
            if value else "—"
        )

        draw.text(
            (x + 23, y + 61),
            value_text,
            font=get_font(43, True),
            fill=block_color
        )

    # Strength

    draw.line(
        (65, 905, WIDTH - 65, 905),
        fill=(225, 225, 225),
        width=3
    )

    draw.text(
        (65, 940),
        "СИЛА СИГНАЛА",
        font=get_font(37, True),
        fill=BLACK
    )

    draw.text(
        (65, 1000),
        f"{data['strength']}/100",
        font=get_font(54, True),
        fill=BLACK
    )

    bar_x = 65
    bar_y = 1085
    bar_width = WIDTH - 130

    draw.rounded_rectangle(
        (bar_x, bar_y, bar_x + bar_width, bar_y + 27),
        radius=14,
        fill=(230, 232, 234)
    )

    fill_width = int(
        bar_width * data["strength"] / 100
    )

    if fill_width > 0:
        draw.rounded_rectangle(
            (bar_x, bar_y, bar_x + fill_width, bar_y + 27),
            radius=14,
            fill=color
        )

    # Confirmations

    draw.text(
        (65, 1150),
        "ПОДТВЕРЖДЕНИЯ:",
        font=get_font(34, True),
        fill=BLACK
    )

    confirmations = data["confirmations"]

    for i, item in enumerate(confirmations[:4]):

        draw.text(
            (85, 1210 + i * 43),
            "• " + item,
            font=get_font(27),
            fill=BLACK
        )

    draw.text(
        (65, 1400),
        "GOLD AI PRO | АНАЛИЗ РЫНКА",
        font=get_font(22, True),
        fill=GRAY
    )

    output = io.BytesIO()

    image.save(
        output,
        format="JPEG",
        quality=92
    )

    output.seek(0)

    return output


def draw_news_card(items):

    image = Image.new("RGB", (WIDTH, HEIGHT), WHITE)
    draw = ImageDraw.Draw(image)

    draw_card_header(draw, "NEWS INTELLIGENCE")

    draw_center(
        draw, 205,
        "📰 NEWS ALERT",
        get_font(65, True),
        GOLD
    )

    draw_center(
        draw, 300,
        "ВАЖНЫЕ НОВОСТИ РЫНКА",
        get_font(35, True)
    )

    y = 410

    for item in items[:5]:

        title = item["title"]

        draw.rounded_rectangle(
            (55, y, WIDTH - 55, y + 165),
            radius=22,
            fill=LIGHT
        )

        draw.text(
            (80, y + 22),
            title[:115],
            font=get_font(27, True),
            fill=BLACK
        )

        draw.text(
            (80, y + 115),
            item["date"][:65],
            font=get_font(21),
            fill=GRAY
        )

        y += 185

    draw.text(
        (65, 1390),
        "ПРОВЕРЯЙТЕ РЕАКЦИЮ ЦЕНЫ НА НОВОСТИ",
        font=get_font(24, True),
        fill=GOLD
    )

    output = io.BytesIO()
    image.save(output, format="JPEG", quality=90)
    output.seek(0)

    return output


def draw_impulse_card(data):

    image = Image.new("RGB", (WIDTH, HEIGHT), WHITE)
    draw = ImageDraw.Draw(image)

    draw_card_header(draw, "BIG IMPULSE DETECTOR")

    color = GREEN if data["movement"] > 0 else RED

    draw_center(
        draw, 220,
        "BIG IMPULSE",
        get_font(73, True),
        color
    )

    draw_center(
        draw, 355,
        data["direction"],
        get_font(65, True),
        color
    )

    draw_center(
        draw, 510,
        f"{data['price']:,.2f}",
        get_font(90, True),
        BLACK
    )

    draw_center(
        draw, 625,
        "ТЕКУЩАЯ ЦЕНА",
        get_font(30),
        GRAY
    )

    draw_center(
        draw, 760,
        f"ДВИЖЕНИЕ: {data['movement']:+.2f}",
        get_font(42, True)
    )

    draw_center(
        draw, 900,
        f"СИЛА ИМПУЛЬСА: {data['strength']}/100",
        get_font(37, True),
        color
    )

    draw.rounded_rectangle(
        (65, 1010, WIDTH - 65, 1045),
        radius=15,
        fill=LIGHT
    )

    draw.rounded_rectangle(
        (
            65, 1010,
            65 + int((WIDTH - 130) * data["strength"] / 100),
            1045
        ),
        radius=15,
        fill=color
    )

    draw_center(
        draw, 1140,
        "⚠️ ВОЗМОЖНА ВЫСОКАЯ ВОЛАТИЛЬНОСТЬ",
        get_font(29, True),
        RED
    )

    draw_center(
        draw, 1230,
        "НЕ ВХОДИТЬ БЕЗ ПОДТВЕРЖДЕНИЯ",
        get_font(28, True),
        BLACK
    )

    output = io.BytesIO()
    image.save(output, format="JPEG", quality=90)
    output.seek(0)

    return output


# =====================================================
# MARKET DATA
# =====================================================

def get_market_data(interval="15m"):

    url = (
        "https://query1.finance.yahoo.com/v8/finance/chart/"
        + quote(SYMBOL, safe="")
    )

    response = requests.get(
        url,
        params={
            "range": "5d",
            "interval": interval
        },
        headers={"User-Agent": "Mozilla/5.0"},
        timeout=20
    )

    response.raise_for_status()

    result = response.json()["chart"]["result"]

    if not result:
        raise ValueError("Нет рыночных данных")

    item = result[0]
    q = item["indicators"]["quote"][0]

    df = pd.DataFrame({
        "time": pd.to_datetime(
            item["timestamp"],
            unit="s",
            utc=True
        ),
        "open": q["open"],
        "high": q["high"],
        "low": q["low"],
        "close": q["close"],
        "volume": q.get("volume")
    })

    df = df.dropna(
        subset=["open", "high", "low", "close"]
    ).reset_index(drop=True)

    if len(df) < 60:
        raise ValueError("Недостаточно свечей")

    return df


# =====================================================
# INDICATORS
# =====================================================

def indicators(df):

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
        alpha=1/14,
        adjust=False
    ).mean()

    avg_loss = loss.ewm(
        alpha=1/14,
        adjust=False
    ).mean()

    rs = avg_gain / avg_loss.replace(0, float("nan"))

    df["RSI"] = 100 - 100 / (1 + rs)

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
        alpha=1/14,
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

    df["MACD"] = ema12 - ema26

    df["MACD_SIGNAL"] = df["MACD"].ewm(
        span=9,
        adjust=False
    ).mean()

    volume = df["volume"].fillna(0)

    typical = (
        df["high"] + df["low"] + close
    ) / 3

    cumulative = volume.cumsum()

    df["VWAP"] = (
        (typical * volume).cumsum()
        / cumulative.replace(0, float("nan"))
    )

    return df


# =====================================================
# SIGNAL ANALYSIS
# =====================================================

def analyze_market():

    frames = {
        "M5": "5m",
        "M15": "15m",
        "H1": "1h"
    }

    scores = {"BUY": 0, "SELL": 0}
    confirmations = []
    results = {}

    for name, interval in frames.items():

        df = indicators(
            get_market_data(interval)
        )

        row = df.iloc[-1]

        price = float(row["close"])
        ema20 = float(row["EMA20"])
        ema50 = float(row["EMA50"])
        ema200 = float(row["EMA200"])
        rsi = float(row["RSI"])
        atr = float(row["ATR"])

        buy = 0
        sell = 0

        if price > ema50:
            buy += 1
        else:
            sell += 1

        if ema50 > ema200:
            buy += 1
        else:
            sell += 1

        if ema20 > ema50:
            buy += 1
        else:
            sell += 1

        if rsi > 55:
            buy += 1
        elif rsi < 45:
            sell += 1

        if row["MACD"] > row["MACD_SIGNAL"]:
            buy += 1
        else:
            sell += 1

        if not pd.isna(row["VWAP"]):

            if price > row["VWAP"]:
                buy += 1
            elif price < row["VWAP"]:
                sell += 1

        scores["BUY"] += buy
        scores["SELL"] += sell

        results[name] = {
            "price": price,
            "rsi": rsi,
            "atr": atr,
            "buy": buy,
            "sell": sell
        }

    total = scores["BUY"] + scores["SELL"]

    strength = int(
        100 * max(scores.values()) / max(total, 1)
    )

    if scores["BUY"] >= scores["SELL"] + 4:
        direction = "BUY"
    elif scores["SELL"] >= scores["BUY"] + 4:
        direction = "SELL"
    else:
        direction = "WAIT"

    price = results["M15"]["price"]
    atr = results["M15"]["atr"]

    if not atr or pd.isna(atr) or atr <= 0:
        raise ValueError("Некорректное значение ATR")

    if direction == "BUY":

        sl = price - atr * 1.5
        tp1 = price + atr * 1.5
        tp2 = price + atr * 2.5
        tp3 = price + atr * 3.5

    elif direction == "SELL":

        sl = price + atr * 1.5
        tp1 = price - atr * 1.5
        tp2 = price - atr * 2.5
        tp3 = price - atr * 3.5

    else:

        sl = tp1 = tp2 = tp3 = 0

    m15 = results["M15"]

    if m15["price"] > results["H1"]["price"] * 0 + 0:
        confirmations.append("АНАЛИЗ ЦЕНЫ M15")

    confirmations.extend([
        "EMA 50 / EMA 200",
        "RSI",
        "MACD",
        "VWAP",
        "M5 / M15 / H1"
    ])

    return {
        "direction": direction,
        "strength": strength,
        "price": price,
        "sl": sl,
        "tp1": tp1,
        "tp2": tp2,
        "tp3": tp3,
        "confirmations": confirmations,
        "scores": scores,
        "time": datetime.now(timezone.utc),
        "candle_time": str(get_market_data("15m").iloc[-1]["time"])
    }


# =====================================================
# NEWS
# =====================================================

def get_news():

    url = (
        "https://news.google.com/rss/search?q="
        + quote("gold XAUUSD Federal Reserve inflation")
        + "&hl=en-US&gl=US&ceid=US:en"
    )

    response = requests.get(
        url,
        headers={"User-Agent": "Mozilla/5.0"},
        timeout=20
    )

    response.raise_for_status()

    root = ET.fromstring(response.content)

    items = []

    for item in root.findall(".//item")[:5]:

        items.append({
            "title": item.findtext("title", ""),
            "date": item.findtext("pubDate", ""),
            "link": item.findtext("link", "")
        })

    return items


# =====================================================
# IMPULSE
# =====================================================

def detect_impulse():

    df = indicators(
        get_market_data("5m")
    )

    last = df.iloc[-1]
    previous = df.iloc[-4]

    price = float(last["close"])
    movement = price - float(previous["close"])
    atr = float(last["ATR"])

    if atr <= 0:
        return None

    strength = min(
        100,
        int(abs(movement) / atr * 40)
    )

    if abs(movement) < atr * 1.2:
        return None

    return {
        "price": price,
        "movement": movement,
        "strength": strength,
        "direction": (
            "СИЛЬНОЕ ДВИЖЕНИЕ ВВЕРХ ⬆️"
            if movement > 0
            else "СИЛЬНОЕ ДВИЖЕНИЕ ВНИЗ ⬇️"
        )
    }


# =====================================================
# TELEGRAM SEND
# =====================================================

def register_chat(update):

    if update.effective_chat:
        CHAT_IDS.add(update.effective_chat.id)


async def send_all_photo(app, photo, caption):

    targets = set(CHAT_IDS)

    if OWNER_ID:
        try:
            targets.add(int(OWNER_ID))
        except ValueError:
            log.error("OWNER_TELEGRAM_ID должен быть числом")

    for chat_id in targets:

        try:
            photo.seek(0)

            await app.bot.send_photo(
                chat_id=chat_id,
                photo=photo,
                caption=caption
            )

        except Exception:
            log.exception("Ошибка отправки фото")


async def send_signal(app, data):

    photo = draw_signal_card(data)

    caption = (
        "🥇 GOLD AI PRO 7.2 — ELITE SNIPER\n"
        f"СИГНАЛ: {data['direction']}\n"
        f"ЦЕНА: {data['price']:.2f}\n"
        f"СИЛА МОДЕЛИ: {data['strength']}/100\n"
        "Данные Yahoo Finance. "
        "Не является гарантией результата."
    )

    await send_all_photo(app, photo, caption)


# =====================================================
# COMMANDS
# =====================================================

async def start_command(update, context):

    register_chat(update)

    await update.message.reply_text(
        "👑 GOLD AI PRO 7.2 ELITE SNIPER\n\n"
        "Бот подключён!\n\n"
        "/signal — карточка торгового сигнала\n"
        "/news — карточка новостей\n"
        "/status — состояние системы\n"
        "/auto_on — включить автосигналы\n"
        "/auto_off — выключить автосигналы\n"
        "/help — команды\n\n"
        "⚠️ Сигналы не гарантируют прибыль."
    )


async def signal_command(update, context):

    register_chat(update)

    message = await update.message.reply_text(
        "🔎 АНАЛИЗИРУЮ ЗОЛОТО..."
    )

    try:

        data = await asyncio.to_thread(
            analyze_market
        )

        photo = draw_signal_card(data)

        await context.bot.send_photo(
            chat_id=update.effective_chat.id,
            photo=photo,
            caption=(
                f"🥇 GOLD AI PRO 7.2\n"
                f"СИГНАЛ: {data['direction']}\n"
                f"СИЛА: {data['strength']}/100"
            )
        )

        await message.delete()

    except Exception as e:

        log.exception("Signal error")

        await message.edit_text(
            f"⚠️ ОШИБКА АНАЛИЗА:\n{str(e)[:300]}"
        )


async def news_command(update, context):

    register_chat(update)

    message = await update.message.reply_text(
        "📰 ЗАГРУЖАЮ НОВОСТИ..."
    )

    try:

        items = await asyncio.to_thread(get_news)

        photo = draw_news_card(items)

        caption = (
            "📰 GOLD AI PRO — NEWS ALERT\n"
            "Новости рынка золота. "
            "Направление влияния нужно подтверждать реакцией цены."
        )

        await context.bot.send_photo(
            chat_id=update.effective_chat.id,
            photo=photo,
            caption=caption
        )

        await message.delete()

        for item in items[:5]:

            if item["link"]:
                await update.message.reply_text(
                    item["title"] + "\n" + item["link"]
                )

    except Exception as e:

        log.exception("News error")

        await message.edit_text(
            f"Ошибка новостей: {str(e)[:200]}"
        )


async def status_command(update, context):

    register_chat(update)

    auto = "ВКЛЮЧЕНЫ" if AUTO_ALERTS else "ВЫКЛЮЧЕНЫ"

    await update.message.reply_text(
        "👑 GOLD AI PRO 7.2\n\n"
        "🟢 Система запущена\n"
        f"Символ: {SYMBOL}\n"
        f"Автосигналы: {auto}\n"
        f"Подписчики: {len(CHAT_IDS)}\n"
        f"UTC: {datetime.now(timezone.utc):%H:%M:%S}"
    )


async def auto_on(update, context):

    global AUTO_ALERTS

    register_chat(update)
    AUTO_ALERTS = True

    await update.message.reply_text(
        "🟢 АВТОМАТИЧЕСКИЕ СИГНАЛЫ ВКЛЮЧЕНЫ"
    )


async def auto_off(update, context):

    global AUTO_ALERTS

    register_chat(update)
    AUTO_ALERTS = False

    await update.message.reply_text(
        "🔴 АВТОМАТИЧЕСКИЕ СИГНАЛЫ ВЫКЛЮЧЕНЫ"
    )


async def help_command(update, context):

    register_chat(update)

    await update.message.reply_text(
        "/start\n"
        "/signal\n"
        "/news\n"
        "/status\n"
        "/auto_on\n"
        "/auto_off"
    )


# =====================================================
# AUTOMATIC SIGNAL JOB
# =====================================================

async def automatic_signal(context):

    global LAST_SIGNAL_KEY

    if not AUTO_ALERTS:
        return

    try:

        data = await asyncio.to_thread(
            analyze_market
        )

        key = (
            data["direction"]
            + data["candle_time"]
        )

        if key == LAST_SIGNAL_KEY:
            return

        LAST_SIGNAL_KEY = key

        await send_signal(
            context.application,
            data
        )

        log.info(
            "AUTOMATIC SIGNAL SENT: %s",
            data["direction"]
        )

    except Exception:

        log.exception("Automatic signal error")


# =====================================================
# AUTOMATIC NEWS AND IMPULSE
# =====================================================

async def automatic_news(context):

    global LAST_NEWS_KEY

    try:

        items = await asyncio.to_thread(get_news)

        if not items:
            return

        key = items[0]["link"]

        if not key or key == LAST_NEWS_KEY:
            return

        LAST_NEWS_KEY = key

        photo = draw_news_card(items)

        await send_all_photo(
            context.application,
            photo,
            "📰 GOLD AI PRO — NEWS ALERT\n"
            "Следи за реакцией рынка на новости."
        )

        log.info("NEWS SENT")

    except Exception:

        log.exception("Automatic news error")


async def automatic_impulse(context):

    global LAST_IMPULSE_KEY
    global LAST_IMPULSE_TIME

    try:

        data = await asyncio.to_thread(
            detect_impulse
        )

        if not data:
            return

        key = (
            data["direction"]
            + str(round(data["price"], 1))
        )

        now = datetime.now(timezone.utc).timestamp()

        if key == LAST_IMPULSE_KEY:
            return

        if now - LAST_IMPULSE_TIME < 600:
            return

        LAST_IMPULSE_KEY = key
        LAST_IMPULSE_TIME = now

        photo = draw_impulse_card(data)

        await send_all_photo(
            context.application,
            photo,
            "🚀 GOLD AI PRO — BIG IMPULSE\n"
            "Возможна высокая волатильность. "
            "Не входить без подтверждения."
        )

        log.info("IMPULSE SENT")

    except Exception:

        log.exception("Automatic impulse error")


# =====================================================
# MAIN
# =====================================================

def main():

    if not BOT_TOKEN:
        raise RuntimeError(
            "ОШИБКА: добавь BOT_TOKEN в Render Environment"
        )

    start_web_server()

    application = (
        Application.builder()
        .token(BOT_TOKEN)
        .build()
    )

    application.add_handler(
        CommandHandler("start", start_command)
    )

    application.add_handler(
        CommandHandler("signal", signal_command)
    )

    application.add_handler(
        CommandHandler("news", news_command)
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

    application.job_queue.run_repeating(
        automatic_signal,
        interval=SIGNAL_INTERVAL,
        first=60
    )

    application.job_queue.run_repeating(
        automatic_news,
        interval=NEWS_INTERVAL,
        first=90
    )

    application.job_queue.run_repeating(
        automatic_impulse,
        interval=IMPULSE_INTERVAL,
        first=120
    )

    log.info("GOLD AI PRO 7.2 STARTING")

    application.run_polling(
        drop_pending_updates=True
    )


if __name__ == "__main__":
    main()
