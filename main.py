
import os
import io
import time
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
# GOLD AI PRO 7.3 — FREE MARKET EDITION
# =====================================================

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
OWNER_ID = os.getenv("OWNER_TELEGRAM_ID", "").strip()

SYMBOL = os.getenv("YAHOO_SYMBOL", "GC=F").strip()

SIGNAL_INTERVAL = 300
NEWS_INTERVAL = 1800
IMPULSE_INTERVAL = 120

AUTO_ALERTS = True

CHAT_IDS = set()

LAST_SIGNAL_KEY = ""
LAST_NEWS_KEY = ""
LAST_IMPULSE_KEY = ""
LAST_IMPULSE_TIME = 0

SOURCE_NAME = "Yahoo Finance GC=F"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s"
)

log = logging.getLogger("GOLD_AI_PRO")

SESSION = requests.Session()
SESSION.headers.update({
    "User-Agent": "Mozilla/5.0"
})

# =====================================================
# RENDER SERVER
# =====================================================

class HealthHandler(BaseHTTPRequestHandler):

    def do_GET(self):

        if self.path in ("/", "/health", "/healthz"):

            body = b"GOLD AI PRO 7.3 ONLINE"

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

    log.info("HEALTH SERVER STARTED: %s", port)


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

    paths = (
        [
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"
        ]
        if bold else
        [
            "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"
        ]
    )

    for path in paths:
        if os.path.exists(path):
            return ImageFont.truetype(path, size)

    return ImageFont.load_default()


def center(draw, y, text, font, color=BLACK):

    box = draw.textbbox((0, 0), text, font=font)

    x = (WIDTH - (box[2] - box[0])) // 2

    draw.text(
        (x, y),
        text,
        font=font,
        fill=color
    )


def header(draw, subtitle):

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


def make_output(image):

    output = io.BytesIO()

    image.save(
        output,
        format="JPEG",
        quality=90
    )

    output.seek(0)

    return output


def draw_signal(data):

    image = Image.new("RGB", (WIDTH, HEIGHT), WHITE)
    draw = ImageDraw.Draw(image)

    header(draw, "7.3 FREE MARKET EDITION")

    direction = data["direction"]

    if direction == "BUY":
        color = GREEN
        subtitle = "СИГНАЛ НА ПОКУПКУ"

    elif direction == "SELL":
        color = RED
        subtitle = "СИГНАЛ НА ПРОДАЖУ"

    else:
        color = GOLD
        subtitle = "ОЖИДАНИЕ ПОДТВЕРЖДЕНИЯ"

    center(draw, 185, direction, get_font(100, True), color)
    center(draw, 300, subtitle, get_font(38, True))

    center(
        draw,
        385,
        f"{data['price']:,.2f}",
        get_font(94, True)
    )

    center(
        draw,
        490,
        "ОРИЕНТИРОВОЧНАЯ ЦЕНА ЗОЛОТА",
        get_font(29),
        GRAY
    )

    blocks = [
        ("ENTRY", data["price"], BLACK),
        ("STOP LOSS", data["sl"], RED),
        ("TAKE PROFIT 1", data["tp1"], GREEN),
        ("TAKE PROFIT 2", data["tp2"], GREEN),
        ("TAKE PROFIT 3", data["tp3"], GREEN),
    ]

    positions = [
        (65, 555),
        (555, 555),
        (65, 710),
        (555, 710),
        (65, 865)
    ]

    for (label, value, color), (x, y) in zip(
        blocks, positions
    ):

        draw.rounded_rectangle(
            (x, y, x + 455, y + 130),
            radius=22,
            fill=LIGHT
        )

        draw.text(
            (x + 23, y + 16),
            label,
            font=get_font(25),
            fill=GRAY
        )

        value_text = (
            f"{value:,.2f}"
            if value is not None and value > 0
            else "—"
        )

        draw.text(
            (x + 23, y + 58),
            value_text,
            font=get_font(42, True),
            fill=color
        )

    draw.line(
        (65, 1030, WIDTH - 65, 1030),
        fill=(225, 225, 225),
        width=3
    )

    draw.text(
        (65, 1060),
        "СИЛА СИГНАЛА",
        font=get_font(35, True),
        fill=BLACK
    )

    draw.text(
        (65, 1115),
        f"{data['strength']}/100",
        font=get_font(50, True),
        fill=color
    )

    bar_width = WIDTH - 130

    draw.rounded_rectangle(
        (65, 1190, 65 + bar_width, 1220),
        radius=12,
        fill=LIGHT
    )

    fill = int(
        bar_width * data["strength"] / 100
    )

    if fill > 0:

        draw.rounded_rectangle(
            (65, 1190, 65 + fill, 1220),
            radius=12,
            fill=color
        )

    draw.text(
        (65, 1260),
        "ПОДТВЕРЖДЕНИЯ:",
        font=get_font(29, True),
        fill=BLACK
    )

    for i, item in enumerate(data["confirmations"][:3]):

        draw.text(
            (80, 1310 + i * 36),
            "• " + item,
            font=get_font(23),
            fill=BLACK
        )

    return make_output(image)


def draw_news(items):

    image = Image.new("RGB", (WIDTH, HEIGHT), WHITE)
    draw = ImageDraw.Draw(image)

    header(draw, "NEWS INTELLIGENCE")

    center(draw, 205, "NEWS ALERT", get_font(65, True), GOLD)

    center(
        draw,
        300,
        "ВАЖНЫЕ НОВОСТИ РЫНКА",
        get_font(35, True)
    )

    y = 410

    if not items:
        draw.text(
            (75, y),
            "НОВЫХ НОВОСТЕЙ НЕ НАЙДЕНО",
            font=get_font(32, True),
            fill=GRAY
        )

    for item in items[:5]:

        draw.rounded_rectangle(
            (55, y, WIDTH - 55, y + 165),
            radius=22,
            fill=LIGHT
        )

        title = item["title"][:100]

        draw.text(
            (80, y + 25),
            title,
            font=get_font(26, True),
            fill=BLACK
        )

        draw.text(
            (80, y + 115),
            item["date"][:65],
            font=get_font(20),
            fill=GRAY
        )

        y += 185

    return make_output(image)


def draw_impulse(data):

    image = Image.new("RGB", (WIDTH, HEIGHT), WHITE)
    draw = ImageDraw.Draw(image)

    header(draw, "BIG IMPULSE DETECTOR")

    color = GREEN if data["movement"] > 0 else RED

    center(
        draw,
        220,
        "BIG IMPULSE",
        get_font(73, True),
        color
    )

    center(
        draw,
        355,
        data["direction"],
        get_font(48, True),
        color
    )

    center(
        draw,
        510,
        f"{data['price']:,.2f}",
        get_font(90, True)
    )

    center(
        draw,
        625,
        "ОРИЕНТИРОВОЧНАЯ ЦЕНА",
        get_font(30),
        GRAY
    )

    center(
        draw,
        760,
        f"ДВИЖЕНИЕ: {data['movement']:+.2f}",
        get_font(42, True)
    )

    center(
        draw,
        900,
        f"СИЛА: {data['strength']}/100",
        get_font(45, True),
        color
    )

    center(
        draw,
        1120,
        "ВЫСОКАЯ ВОЛАТИЛЬНОСТЬ",
        get_font(37, True),
        RED
    )

    center(
        draw,
        1220,
        "НЕ ВХОДИТЬ БЕЗ ПОДТВЕРЖДЕНИЯ",
        get_font(27, True)
    )

    return make_output(image)


# =====================================================
# FREE MARKET DATA — YAHOO FINANCE
# =====================================================

def get_market_data(interval):

    settings = {
        "5m": ("5d", 300, 1200),
        "15m": ("1mo", 900, 2700),
        "1h": ("3mo", 3600, 10800)
    }

    if interval not in settings:
        raise ValueError("Неизвестный таймфрейм")

    period, seconds, max_age = settings[interval]

    url = (
        "https://query1.finance.yahoo.com/v8/finance/chart/"
        + quote(SYMBOL, safe="")
    )

    response = SESSION.get(
        url,
        params={
            "range": period,
            "interval": interval
        },
        timeout=20
    )

    response.raise_for_status()

    payload = response.json()

    if payload.get("chart", {}).get("error"):
        raise ValueError("Yahoo Finance вернул ошибку")

    results = payload["chart"].get("result")

    if not results:
        raise ValueError("Рыночные данные отсутствуют")

    item = results[0]

    timestamps = item.get("timestamp")

    if not timestamps:
        raise ValueError("Нет времени свечей")

    q = item["indicators"]["quote"][0]

    df = pd.DataFrame({
        "time": pd.to_datetime(
            timestamps,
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

    # Последнюю свечу исключаем:
    # она может ещё формироваться.

    df = df.iloc[:-1].copy()

    if len(df) < 50:
        raise ValueError("Недостаточно закрытых свечей")

    last_time = df.iloc[-1]["time"]

    now = datetime.now(timezone.utc)

    candle_close_time = (
        last_time.timestamp() + seconds
    )

    age = now.timestamp() - candle_close_time

    if age > max_age:
        raise ValueError(
            f"УСТАРЕВШИЕ ДАННЫЕ {interval}: "
            f"{age / 60:.1f} минут"
        )

    return df.reset_index(drop=True)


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
# MARKET ANALYSIS
# =====================================================

def analyze_market():

    frames = {
        "M5": "5m",
        "M15": "15m",
        "H1": "1h"
    }

    scores = {
        "BUY": 0,
        "SELL": 0
    }

    results = {}
    confirmations = []

    for name, interval in frames.items():

        df = indicators(
            get_market_data(interval)
        )

        if len(df) < 205:
            raise ValueError(
                f"Недостаточно истории для EMA200: {name}"
            )

        row = df.iloc[-1]

        values = [
            row["close"],
            row["EMA20"],
            row["EMA50"],
            row["EMA200"],
            row["RSI"],
            row["ATR"],
            row["MACD"],
            row["MACD_SIGNAL"]
        ]

        if not all(pd.notna(x) for x in values):
            raise ValueError("Некорректные индикаторы")

        price = float(row["close"])

        buy = 0
        sell = 0

        if price > row["EMA50"]:
            buy += 1
        else:
            sell += 1

        if row["EMA50"] > row["EMA200"]:
            buy += 1
        else:
            sell += 1

        if row["EMA20"] > row["EMA50"]:
            buy += 1
        else:
            sell += 1

        if row["RSI"] > 55:
            buy += 1
        elif row["RSI"] < 45:
            sell += 1

        if row["MACD"] > row["MACD_SIGNAL"]:
            buy += 1
        else:
            sell += 1

        if pd.notna(row["VWAP"]):

            if price > row["VWAP"]:
                buy += 1
            elif price < row["VWAP"]:
                sell += 1

        scores["BUY"] += buy
        scores["SELL"] += sell

        results[name] = {
            "price": price,
            "rsi": float(row["RSI"]),
            "atr": float(row["ATR"]),
            "time": row["time"]
        }

    total = scores["BUY"] + scores["SELL"]

    strength = int(
        100 * max(scores.values()) / max(total, 1)
    )

    # Дополнительная фильтрация

    if (
        scores["BUY"] >= scores["SELL"] + 4
        and results["M15"]["price"] > results["H1"]["price"] * 0.995
    ):
        direction = "BUY"

    elif (
        scores["SELL"] >= scores["BUY"] + 4
        and results["M15"]["price"] < results["H1"]["price"] * 1.005
    ):
        direction = "SELL"

    else:
        direction = "WAIT"

    price = results["M15"]["price"]
    atr = results["M15"]["atr"]

    if atr <= 0:
        raise ValueError("Некорректный ATR")

    if direction == "BUY":

        sl = price - atr * 1.5
        tp1 = price + atr * 1.5
        tp2 = price + atr * 2.5
        tp3 = price + atr * 3.5

        confirmations.append("НАПРАВЛЕНИЕ BUY")

    elif direction == "SELL":

        sl = price + atr * 1.5
        tp1 = price - atr * 1.5
        tp2 = price - atr * 2.5
        tp3 = price - atr * 3.5

        confirmations.append("НАПРАВЛЕНИЕ SELL")

    else:

        sl = tp1 = tp2 = tp3 = None

        confirmations.append("НЕТ ДОСТАТОЧНОГО ПОДТВЕРЖДЕНИЯ")

    confirmations.extend([
        "EMA 20 / 50 / 200",
        "RSI / MACD / VWAP",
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
        "candle_time": str(results["M15"]["time"]),
        "updated": datetime.now(timezone.utc)
    }


# =====================================================
# NEWS
# =====================================================

def get_news():

    url = (
        "https://news.google.com/rss/search?q="
        + quote("gold Federal Reserve inflation US dollar")
        + "&hl=en-US&gl=US&ceid=US:en"
    )

    response = SESSION.get(
        url,
        timeout=20
    )

    response.raise_for_status()

    root = ET.fromstring(response.content)

    now = datetime.now(timezone.utc)

    items = []

    for item in root.findall(".//item"):

        pub = item.findtext("pubDate", "")

        try:
            from email.utils import parsedate_to_datetime

            published = parsedate_to_datetime(pub)

            if published.tzinfo is None:
                published = published.replace(
                    tzinfo=timezone.utc
                )

            age = now - published.astimezone(timezone.utc)

            if age.total_seconds() < 0:
                continue

            if age.total_seconds() > 48 * 3600:
                continue

        except Exception:
            continue

        title = item.findtext("title", "")
        link = item.findtext("link", "")

        items.append({
            "title": title,
            "date": pub,
            "link": link
        })

        if len(items) >= 5:
            break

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

    movement = (
        price - float(previous["close"])
    )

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
            "ДВИЖЕНИЕ ВВЕРХ"
            if movement > 0
            else "ДВИЖЕНИЕ ВНИЗ"
        )
    }


# =====================================================
# TELEGRAM
# =====================================================

def register_chat(update):

    if update.effective_chat:
        CHAT_IDS.add(update.effective_chat.id)


async def send_photo_all(app, photo, caption):

    targets = set(CHAT_IDS)

    if OWNER_ID:

        try:
            targets.add(int(OWNER_ID))
        except ValueError:
            log.error("OWNER_TELEGRAM_ID INVALID")

    for chat_id in targets:

        try:

            photo.seek(0)

            await app.bot.send_photo(
                chat_id=chat_id,
                photo=photo,
                caption=caption
            )

        except Exception:
            log.exception("PHOTO SEND ERROR")


async def send_signal(app, data):

    photo = draw_signal(data)

    caption = (
        "🥇 GOLD AI PRO 7.3\n"
        f"СИГНАЛ: {data['direction']}\n"
        f"ЦЕНА: {data['price']:.2f}\n"
        f"СИЛА: {data['strength']}/100\n"
        f"ИСТОЧНИК: {SOURCE_NAME}\n"
        "⚠️ Цена не является котировкой Bybit CFD."
    )

    await send_photo_all(
        app,
        photo,
        caption
    )


# =====================================================
# COMMANDS
# =====================================================

async def start_command(update, context):

    register_chat(update)

    await update.message.reply_text(
        "👑 GOLD AI PRO 7.3\n"
        "FREE MARKET EDITION\n\n"
        "🟢 Бот подключён\n\n"
        "/signal — торговый анализ\n"
        "/news — новости\n"
        "/impulse — импульс\n"
        "/status — состояние\n"
        "/auto_on — автосигналы\n"
        "/auto_off — отключить\n"
        "/help — команды\n\n"
        "⚠️ Источник: Yahoo Finance GC=F.\n"
        "Это не точная цена Bybit CFD."
    )


async def signal_command(update, context):

    register_chat(update)

    message = await update.message.reply_text(
        "🔎 GOLD AI PRO\n"
        "АНАЛИЗИРУЮ РЫНОК..."
    )

    try:

        data = await asyncio.to_thread(
            analyze_market
        )

        photo = draw_signal(data)

        await context.bot.send_photo(
            chat_id=update.effective_chat.id,
            photo=photo,
            caption=(
                f"🥇 GOLD AI PRO 7.3\n"
                f"{data['direction']}\n"
                f"Цена: {data['price']:.2f}\n"
                f"Сила: {data['strength']}/100\n"
                f"Источник: {SOURCE_NAME}\n"
                "Не является котировкой Bybit CFD."
            )
        )

        await message.delete()

    except Exception as e:

        log.exception("SIGNAL ERROR")

        await message.edit_text(
            "⚠️ СИГНАЛ НЕ СОЗДАН\n\n"
            + str(e)[:250]
            + "\n\nПроверь данные и рынок."
        )


async def news_command(update, context):

    register_chat(update)

    message = await update.message.reply_text(
        "📰 ЗАГРУЖАЮ НОВОСТИ..."
    )

    try:

        items = await asyncio.to_thread(get_news)

        photo = draw_news(items)

        await context.bot.send_photo(
            chat_id=update.effective_chat.id,
            photo=photo,
            caption=(
                "📰 GOLD AI PRO — NEWS ALERT\n"
                "Только новости за последние 48 часов.\n"
                "Направление влияния проверяй по реакции цены."
            )
        )

        await message.delete()

        for item in items:

            if item["link"]:

                await update.message.reply_text(
                    item["title"] + "\n" + item["link"]
                )

    except Exception as e:

        log.exception("NEWS ERROR")

        await message.edit_text(
            "⚠️ ОШИБКА НОВОСТЕЙ: " + str(e)[:200]
        )


async def impulse_command(update, context):

    register_chat(update)

    message = await update.message.reply_text(
        "🚀 ПРОВЕРЯЮ ИМПУЛЬС..."
    )

    try:

        data = await asyncio.to_thread(
            detect_impulse
        )

        if not data:

            await message.edit_text(
                "🟡 СИЛЬНОГО ИМПУЛЬСА НЕТ"
            )
            return

        photo = draw_impulse(data)

        await context.bot.send_photo(
            chat_id=update.effective_chat.id,
            photo=photo,
            caption=(
                "🚀 BIG IMPULSE\n"
                f"Цена: {data['price']:.2f}\n"
                f"Движение: {data['movement']:+.2f}\n"
                f"Сила: {data['strength']}/100"
            )
        )

        await message.delete()

    except Exception as e:

        log.exception("IMPULSE ERROR")

        await message.edit_text(
            "⚠️ ОШИБКА: " + str(e)[:200]
        )


async def status_command(update, context):

    register_chat(update)

    await update.message.reply_text(
        "👑 GOLD AI PRO 7.3\n\n"
        "🟢 TELEGRAM: ONLINE\n"
        "📡 SOURCE: " + SOURCE_NAME + "\n"
        "⚠️ НЕ BYBIT CFD PRICE\n"
        f"Автосигналы: {'ВКЛЮЧЕНЫ' if AUTO_ALERTS else 'ВЫКЛЮЧЕНЫ'}\n"
        f"Подписчики: {len(CHAT_IDS)}\n"
        f"UTC: {datetime.now(timezone.utc):%H:%M:%S}"
    )


async def auto_on(update, context):

    global AUTO_ALERTS

    register_chat(update)
    AUTO_ALERTS = True

    await update.message.reply_text(
        "🟢 АВТОСИГНАЛЫ ВКЛЮЧЕНЫ"
    )


async def auto_off(update, context):

    global AUTO_ALERTS

    register_chat(update)
    AUTO_ALERTS = False

    await update.message.reply_text(
        "🔴 АВТОСИГНАЛЫ ВЫКЛЮЧЕНЫ"
    )


async def help_command(update, context):

    register_chat(update)

    await update.message.reply_text(
        "/start\n"
        "/signal\n"
        "/news\n"
        "/impulse\n"
        "/status\n"
        "/auto_on\n"
        "/auto_off"
    )


# =====================================================
# AUTOMATIC SIGNAL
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
            "SIGNAL SENT: %s",
            data["direction"]
        )

    except Exception:

        log.exception("AUTO SIGNAL ERROR")


# =====================================================
# AUTOMATIC NEWS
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

        await send_photo_all(
            context.application,
            draw_news(items),
            "📰 GOLD AI PRO 7.3 — NEWS ALERT"
        )

        log.info("NEWS SENT")

    except Exception:

        log.exception("AUTO NEWS ERROR")


# =====================================================
# AUTOMATIC IMPULSE
# =====================================================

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

        now = time.time()

        if key == LAST_IMPULSE_KEY:
            return

        if now - LAST_IMPULSE_TIME < 600:
            return

        LAST_IMPULSE_KEY = key
        LAST_IMPULSE_TIME = now

        await send_photo_all(
            context.application,
            draw_impulse(data),
            "🚀 GOLD AI PRO — BIG IMPULSE"
        )

        log.info("IMPULSE SENT")

    except Exception:

        log.exception("AUTO IMPULSE ERROR")


# =====================================================
# MAIN
# =====================================================

def main():

    if not BOT_TOKEN:
        raise RuntimeError(
            "BOT_TOKEN NOT FOUND"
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

    application.job_queue.run_repeating(
        automatic_signal,
        interval=SIGNAL_INTERVAL,
        first=60
    )

    application.job_queue.run_repeating(
        automatic_news,
        interval=NEWS_INTERVAL,
        first=120
    )

    application.job_queue.run_repeating(
        automatic_impulse,
        interval=IMPULSE_INTERVAL,
        first=180
    )

    log.info("GOLD AI PRO 7.3 STARTING")

    application.run_polling(
        drop_pending_updates=True
    )


if __name__ == "__main__":
    main()
