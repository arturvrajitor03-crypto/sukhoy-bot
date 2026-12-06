
import os
import io
import time
import math
import asyncio
import logging
import threading
import xml.etree.ElementTree as ET

from datetime import datetime, timezone, timedelta
from email.utils import parsedate_to_datetime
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
# GOLD AI PRO 8.0 ELITE
# FREE VERSION — TECHNICAL + NEWS ANALYSIS
# =========================================================

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()

# GC=F = COMEX gold futures, NOT broker XAUUSD.s
SYMBOL = "GC=F"

SCAN_INTERVAL = 300
MIN_SIGNAL_STRENGTH = 70

AUTO_ALERTS = True

CHAT_IDS = set()

LAST_SIGNAL_KEY = ""
LAST_NEWS_CHECK = 0
NEWS_CACHE = None

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s"
)

log = logging.getLogger("GOLD_AI_PRO")

# =========================================================
# HEALTH SERVER FOR RENDER
# =========================================================

class HealthHandler(BaseHTTPRequestHandler):

    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-type", "text/plain")
        self.end_headers()
        self.wfile.write(b"GOLD AI PRO 8.0 ONLINE")

    def log_message(self, *args):
        pass


def start_health_server():

    port = int(os.environ.get("PORT", "10000"))

    server = HTTPServer(
        ("0.0.0.0", port),
        HealthHandler
    )

    server.serve_forever()


threading.Thread(
    target=start_health_server,
    daemon=True
).start()

# =========================================================
# HTTP SESSION
# =========================================================

SESSION = requests.Session()

SESSION.headers.update({
    "User-Agent": "Mozilla/5.0"
})

# =========================================================
# MARKET DATA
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

    last_error = None

    for server in servers:

        url = f"{server}/v8/finance/chart/{SYMBOL}"

        try:

            response = SESSION.get(
                url,
                params=params,
                timeout=20
            )

            response.raise_for_status()

            payload = response.json()

            chart = payload.get("chart", {})

            if chart.get("error"):
                raise ValueError(str(chart["error"]))

            results = chart.get("result")

            if not results:
                raise ValueError("Yahoo не вернул свечи")

            item = results[0]

            timestamps = item.get("timestamp", [])

            quotes = item["indicators"]["quote"][0]

            if not timestamps:
                raise ValueError("Нет временных меток")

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

            df = df.sort_values(
                "time"
            ).reset_index(drop=True)

            if len(df) < 210:
                raise ValueError(
                    f"Недостаточно свечей: {len(df)}"
                )

            return df

        except Exception as e:

            last_error = e

            log.warning(
                "Yahoo %s error: %s",
                server,
                str(e)
            )

    raise RuntimeError(
        f"Нет данных {SYMBOL}: {last_error}"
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

    rs = avg_gain / avg_loss.replace(
        0,
        float("nan")
    )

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

    tr2 = (
        df["high"] - previous_close
    ).abs()

    tr3 = (
        df["low"] - previous_close
    ).abs()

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

def get_timeframe_data(
    interval,
    period,
    max_age_minutes
):

    df = download_candles(
        interval,
        period
    )

    df = calculate_indicators(df)

    # Last CLOSED candle only
    row = df.iloc[-2]

    seconds = {
        "5m": 300,
        "15m": 900,
        "1h": 3600,
    }[interval]

    candle_end = (
        row["time"].timestamp() + seconds
    )

    age_minutes = (
        time.time() - candle_end
    ) / 60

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

    buy = 0
    sell = 0

    if price > row["ema20"]:
        buy += 1
    else:
        sell += 1

    if row["ema20"] > row["ema50"]:
        buy += 1
    else:
        sell += 1

    if row["ema50"] > row["ema200"]:
        buy += 1
    else:
        sell += 1

    if rsi > 52:
        buy += 1
    elif rsi < 48:
        sell += 1

    if row["macd"] > row["macd_signal"]:
        buy += 1
    else:
        sell += 1

    if buy >= sell + 2:
        direction = "BUY"

    elif sell >= buy + 2:
        direction = "SELL"

    else:
        direction = "WAIT"

    strength = int(
        max(buy, sell) / 5 * 100
    )

    return {
        "price": price,
        "rsi": rsi,
        "atr": atr,
        "direction": direction,
        "strength": strength,
        "age": age_minutes,
        "time": row["time"].strftime(
            "%d.%m %H:%M UTC"
        ),
    }

# =========================================================
# NEWS READER
# =========================================================

NEWS_URLS = [
    (
        "https://news.google.com/rss/search?"
        "q=gold+price+XAUUSD"
        "&hl=en-US&gl=US&ceid=US:en"
    ),
    (
        "https://news.google.com/rss/search?"
        "q=Federal+Reserve+interest+rates+inflation"
        "&hl=en-US&gl=US&ceid=US:en"
    ),
    (
        "https://news.google.com/rss/search?"
        "q=US+dollar+treasury+yields+economic+data"
        "&hl=en-US&gl=US&ceid=US:en"
    ),
]

BULLISH_WORDS = [
    "gold rises",
    "gold gains",
    "gold jumps",
    "gold climbs",
    "gold rebounds",
    "gold rally",
    "safe haven demand",
    "dollar weakens",
    "dollar falls",
    "dollar slides",
    "yields fall",
    "yields decline",
    "treasury yields drop",
    "rate cut",
    "fed cuts",
    "dovish fed",
    "geopolitical tensions",
    "war escalates",
    "central bank buying",
]

BEARISH_WORDS = [
    "gold falls",
    "gold drops",
    "gold slides",
    "gold tumbles",
    "gold declines",
    "gold selloff",
    "dollar strengthens",
    "dollar rises",
    "dollar gains",
    "yields rise",
    "yields climb",
    "treasury yields jump",
    "rate hike",
    "fed hikes",
    "hawkish fed",
    "strong jobs data",
    "payrolls beat",
    "inflation hotter",
    "higher than expected inflation",
]

HIGH_IMPACT_WORDS = [
    "federal reserve",
    "fed decision",
    "interest rate",
    "cpi",
    "inflation",
    "nonfarm payroll",
    "non-farm payroll",
    "nfp",
    "fomc",
    "powell",
    "unemployment",
    "pce",
    "treasury yields",
]


def read_news():

    global NEWS_CACHE
    global LAST_NEWS_CHECK

    now = time.time()

    # Cache news for 10 minutes
    if (
        NEWS_CACHE is not None
        and now - LAST_NEWS_CHECK < 600
    ):
        return NEWS_CACHE

    articles = []
    seen = set()

    for url in NEWS_URLS:

        try:

            response = SESSION.get(
                url,
                timeout=20
            )

            response.raise_for_status()

            root = ET.fromstring(
                response.content
            )

            for item in root.findall(".//item"):

                title = item.findtext(
                    "title",
                    ""
                )

                link = item.findtext(
                    "link",
                    ""
                )

                pubdate = item.findtext(
                    "pubDate",
                    ""
                )

                if not title or title in seen:
                    continue

                seen.add(title)

                published = None

                try:
                    published = parsedate_to_datetime(
                        pubdate
                    )

                    if published.tzinfo is None:
                        published = published.replace(
                            tzinfo=timezone.utc
                        )

                except Exception:
                    published = None

                # Ignore news older than 36 hours
                if published:

                    age = (
                        datetime.now(timezone.utc)
                        - published.astimezone(timezone.utc)
                    )

                    if age > timedelta(hours=36):
                        continue

                articles.append({
                    "title": title,
                    "link": link,
                    "published": published,
                })

        except Exception as e:

            log.warning(
                "News source error: %s",
                str(e)
            )

    NEWS_CACHE = articles[:40]
    LAST_NEWS_CHECK = now

    return NEWS_CACHE


def analyze_news():

    articles = read_news()

    if not articles:

        return {
            "direction": "NEUTRAL",
            "strength": 0,
            "impact": "НЕИЗВЕСТНО",
            "count": 0,
            "reason": "Свежие новости не получены",
        }

    score = 0
    high_impact = 0

    bullish_count = 0
    bearish_count = 0

    for article in articles:

        title = article["title"].lower()

        article_score = 0

        for word in BULLISH_WORDS:

            if word in title:
                article_score += 1

        for word in BEARISH_WORDS:

            if word in title:
                article_score -= 1

        if article_score > 0:
            bullish_count += 1

        elif article_score < 0:
            bearish_count += 1

        # Avoid allowing one headline to dominate
        article_score = max(
            -1,
            min(1, article_score)
        )

        score += article_score

        if any(
            word in title
            for word in HIGH_IMPACT_WORDS
        ):
            high_impact += 1

    if score >= 2:
        direction = "BULLISH"

    elif score <= -2:
        direction = "BEARISH"

    else:
        direction = "NEUTRAL"

    strength = min(
        100,
        abs(score) * 15
    )

    if high_impact >= 3:
        impact = "ВЫСОКОЕ"

    elif high_impact >= 1:
        impact = "СРЕДНЕЕ"

    else:
        impact = "НИЗКОЕ"

    if direction == "BULLISH":
        reason = "Новости имеют положительный уклон для золота"

    elif direction == "BEARISH":
        reason = "Новости имеют отрицательный уклон для золота"

    else:
        reason = "Нет единого направления новостей"

    return {
        "direction": direction,
        "strength": strength,
        "impact": impact,
        "count": len(articles),
        "bullish": bullish_count,
        "bearish": bearish_count,
        "reason": reason,
    }

# =========================================================
# TECHNICAL + NEWS DECISION
# =========================================================

def analyze_market():

    m5 = get_timeframe_data(
        "5m",
        "5d",
        25
    )

    m15 = get_timeframe_data(
        "15m",
        "10d",
        45
    )

    h1 = get_timeframe_data(
        "1h",
        "3mo",
        180
    )

    news = analyze_news()

    directions = [
        m5["direction"],
        m15["direction"],
        h1["direction"],
    ]

    technical_direction = "WAIT"

    if directions == [
        "BUY",
        "BUY",
        "BUY"
    ]:
        technical_direction = "BUY"

    elif directions == [
        "SELL",
        "SELL",
        "SELL"
    ]:
        technical_direction = "SELL"

    strength = min(
        m5["strength"],
        m15["strength"],
        h1["strength"]
    )

    final_direction = technical_direction

    # News conflict protection
    if (
        technical_direction == "BUY"
        and news["direction"] == "BEARISH"
        and news["strength"] >= 30
    ):
        final_direction = "WAIT"

    elif (
        technical_direction == "SELL"
        and news["direction"] == "BULLISH"
        and news["strength"] >= 30
    ):
        final_direction = "WAIT"

    if strength < MIN_SIGNAL_STRENGTH:
        final_direction = "WAIT"

    price = m15["price"]
    atr = m15["atr"]

    entry = price

    sl = None
    tp1 = None
    tp2 = None
    tp3 = None

    if final_direction == "BUY":

        sl = entry - atr * 1.5
        tp1 = entry + atr
        tp2 = entry + atr * 2
        tp3 = entry + atr * 3

    elif final_direction == "SELL":

        sl = entry + atr * 1.5
        tp1 = entry - atr
        tp2 = entry - atr * 2
        tp3 = entry - atr * 3

    return {
        "direction": final_direction,
        "technical": technical_direction,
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
        "news": news,
    }

# =========================================================
# LARGE SIGNAL CARD
# =========================================================

def get_font(size):

    paths = [
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/liberation2/LiberationSans-Bold.ttf",
    ]

    for path in paths:

        try:
            return ImageFont.truetype(
                path,
                size
            )

        except Exception:
            pass

    return ImageFont.load_default()


def create_card(title, lines, color):

    width = 1080
    height = max(
        1100,
        260 + len(lines) * 78
    )

    image = Image.new(
        "RGB",
        (width, height),
        (8, 15, 28)
    )

    draw = ImageDraw.Draw(image)

    draw.rounded_rectangle(
        (30, 30, width - 30, height - 30),
        radius=35,
        fill=(17, 27, 45),
        outline=color,
        width=6
    )

    draw.text(
        (70, 75),
        title,
        font=get_font(57),
        fill=color
    )

    y = 180

    for line in lines:

        draw.text(
            (70, y),
            line,
            font=get_font(32),
            fill=(245, 247, 255)
        )

        y += 72

    draw.text(
        (70, height - 105),
        "GOLD AI PRO 8.0 ELITE",
        font=get_font(27),
        fill=(150, 170, 195)
    )

    output = io.BytesIO()

    image.save(
        output,
        format="PNG"
    )

    output.seek(0)

    return output


async def send_card(
    bot,
    chat_id,
    title,
    lines,
    color
):

    photo = create_card(
        title,
        lines,
        color
    )

    await bot.send_photo(
        chat_id=chat_id,
        photo=photo
    )

# =========================================================
# SEND SIGNAL
# =========================================================

async def send_signal(bot, chat_id):

    try:

        data = await asyncio.to_thread(
            analyze_market
        )

        direction = data["direction"]
        news = data["news"]

        if direction == "BUY":

            title = "🟢 BUY — ПОКУПКА"
            color = (0, 220, 120)

        elif direction == "SELL":

            title = "🔴 SELL — ПРОДАЖА"
            color = (245, 65, 75)

        else:

            title = "🟡 WAIT — ОЖИДАНИЕ"
            color = (245, 190, 50)

        if news["direction"] == "BULLISH":
            news_text = "ПОЗИТИВНЫЕ ДЛЯ ЗОЛОТА"

        elif news["direction"] == "BEARISH":
            news_text = "НЕГАТИВНЫЕ ДЛЯ ЗОЛОТА"

        else:
            news_text = "НЕЙТРАЛЬНЫЕ / СМЕШАННЫЕ"

        lines = [
            "━━━━━━━━━━━━━━━━━━━━",
            f"💰 ЦЕНА: {data['price']:.2f}",
            f"🎯 СИЛА МОДЕЛИ: {data['strength']}/100",
            f"📊 ATR M15: {data['atr']:.2f}",
            "━━━━━━━━━━━━━━━━━━━━",
            "📡 ТЕХНИЧЕСКИЙ АНАЛИЗ",
            f"M5: {data['m5']['direction']} | RSI {data['m5']['rsi']:.1f}",
            f"M15: {data['m15']['direction']} | RSI {data['m15']['rsi']:.1f}",
            f"H1: {data['h1']['direction']} | RSI {data['h1']['rsi']:.1f}",
            "━━━━━━━━━━━━━━━━━━━━",
            "📰 СКРЫТЫЙ АНАЛИЗ НОВОСТЕЙ",
            f"ВЛИЯНИЕ: {news_text}",
            f"СИЛА ВЛИЯНИЯ: {news['strength']}/100",
            f"РИСК СОБЫТИЙ: {news['impact']}",
            f"ПРОЧИТАНО МАТЕРИАЛОВ: {news['count']}",
            "━━━━━━━━━━━━━━━━━━━━",
            f"🤖 ТЕХНИЧЕСКОЕ РЕШЕНИЕ: {data['technical']}",
        ]

        if direction != "WAIT":

            lines += [
                "━━━━━━━━━━━━━━━━━━━━",
                f"📍 ENTRY: {data['entry']:.2f}",
                f"🛑 STOP LOSS: {data['sl']:.2f}",
                f"🥇 TAKE PROFIT 1: {data['tp1']:.2f}",
                f"🥈 TAKE PROFIT 2: {data['tp2']:.2f}",
                f"🥉 TAKE PROFIT 3: {data['tp3']:.2f}",
            ]

        else:

            lines += [
                "━━━━━━━━━━━━━━━━━━━━",
                "⛔ НЕТ ПОДТВЕРЖДЕНИЯ",
                "НЕ ОТКРЫВАТЬ СДЕЛКУ",
            ]

            if (
                data["technical"] != "WAIT"
                and news["direction"] != "NEUTRAL"
            ):
                lines.append(
                    "⚠️ ВОЗМОЖНЫЙ КОНФЛИКТ НОВОСТЕЙ И ГРАФИКА"
                )

        lines += [
            "━━━━━━━━━━━━━━━━━━━━",
            "ИСТОЧНИК: GC=F COMEX",
            "⚠️ НЕ ТОЧНАЯ ЦЕНА XAUUSD.s",
            "⚠️ НОВОСТИ НЕ ПРЕДСКАЗЫВАЮТ БУДУЩЕЕ",
            "⚠️ СИГНАЛ НЕ ГАРАНТИРУЕТ ПРИБЫЛЬ",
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
                "❌ НЕТ СВЕЖИХ НАДЁЖНЫХ ДАННЫХ\n\n"
                f"ПРИЧИНА: {str(e)[:350]}\n\n"
                "Бот не будет выдавать сигнал "
                "по старой цене."
            )
        )

# =========================================================
# BIG IMPULSE CHECK
# =========================================================

def detect_impulse():

    df = download_candles(
        "5m",
        "5d"
    )

    df = calculate_indicators(df)

    candle = df.iloc[-2]
    previous = df.iloc[-3]

    interval_end = (
        candle["time"].timestamp() + 300
    )

    age = (
        time.time() - interval_end
    ) / 60

    if age > 25:
        raise ValueError(
            f"Свеча импульса устарела: {age:.0f} минут"
        )

    price = float(candle["close"])

    movement = (
        price - float(previous["close"])
    )

    candle_range = (
        float(candle["high"])
        - float(candle["low"])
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
    }


# =========================================================
# COMMANDS
# =========================================================

async def start(update, context):

    CHAT_IDS.add(
        update.effective_chat.id
    )

    message = (
        "🥇 GOLD AI PRO 8.0 ELITE\n"
        "━━━━━━━━━━━━━━━━━━━━\n\n"
        "🟢 БОТ ЗАПУЩЕН\n"
        "📡 ТЕХНИЧЕСКИЙ АНАЛИЗ\n"
        "📰 СКРЫТЫЙ АНАЛИЗ НОВОСТЕЙ\n"
        "⚡ КОНТРОЛЬ ИМПУЛЬСА\n\n"
        "📊 /signal — ТОРГОВЫЙ СИГНАЛ\n"
        "⚡ /impulse — ПРОВЕРИТЬ ИМПУЛЬС\n"
        "📡 /status — СОСТОЯНИЕ БОТА\n"
        "🔔 /auto_on — АВТОСИГНАЛЫ ВКЛ\n"
        "🔕 /auto_off — АВТОСИГНАЛЫ ВЫКЛ\n"
        "❓ /help — ПОМОЩЬ\n\n"
        "Новости отдельно не отправляются.\n"
        "Они анализируются перед сигналом.\n\n"
        "Источник цены: GC=F COMEX.\n"
        "Это не точная котировка XAUUSD.s."
    )

    await update.message.reply_text(
        message
    )


async def signal_command(update, context):

    CHAT_IDS.add(
        update.effective_chat.id
    )

    await update.message.reply_text(
        "🔍 GOLD AI PRO 8.0\n"
        "ПРОВЕРЯЮ M5 / M15 / H1...\n"
        "ЧИТАЮ ЭКОНОМИЧЕСКИЕ НОВОСТИ..."
    )

    await send_signal(
        context.bot,
        update.effective_chat.id
    )


async def impulse_command(update, context):

    CHAT_IDS.add(
        update.effective_chat.id
    )

    try:

        data = await asyncio.to_thread(
            detect_impulse
        )

        if data is None:

            await update.message.reply_text(
                "⚡ BIG IMPULSE\n\n"
                "🟡 СИЛЬНОГО ИМПУЛЬСА НЕТ"
            )

            return

        news = await asyncio.to_thread(
            analyze_news
        )

        lines = [
            f"🚀 ДВИЖЕНИЕ: {data['direction']}",
            f"💰 ЦЕНА: {data['price']:.2f}",
            f"📊 СИЛА: {data['strength']:.2f} ATR",
            f"📈 ИЗМЕНЕНИЕ: {data['movement']:.2f}",
            f"📰 НОВОСТИ: {news['direction']}",
            f"⚠️ РИСК: {news['impact']}",
            "ИСТОЧНИК: GC=F COMEX",
        ]

        photo = create_card(
            "⚡ BIG IMPULSE",
            lines,
            (255, 170, 35)
        )

        await context.bot.send_photo(
            chat_id=update.effective_chat.id,
            photo=photo
        )

    except Exception as e:

        await update.message.reply_text(
            f"⚡ ИМПУЛЬС НЕ ПРОВЕРЕН\n{str(e)[:250]}"
        )


async def status_command(update, context):

    message = (
        "🥇 GOLD AI PRO 8.0 STATUS\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "🟢 TELEGRAM: ONLINE\n"
        f"📡 SYMBOL: {SYMBOL}\n"
        f"🔔 AUTO ALERTS: {'ON' if AUTO_ALERTS else 'OFF'}\n"
        f"👥 CHATS: {len(CHAT_IDS)}\n"
        f"⏱ SCAN: {SCAN_INTERVAL} SEC\n"
        "📰 NEWS: INTERNAL ANALYSIS\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "Цены и свежесть проверяются "
        "при каждом анализе."
    )

    await update.message.reply_text(
        message
    )


async def auto_on(update, context):

    global AUTO_ALERTS

    AUTO_ALERTS = True

    CHAT_IDS.add(
        update.effective_chat.id
    )

    await update.message.reply_text(
        "🔔 АВТОСИГНАЛЫ ВКЛЮЧЕНЫ"
    )


async def auto_off(update, context):

    global AUTO_ALERTS

    AUTO_ALERTS = False

    await update.message.reply_text(
        "🔕 АВТОСИГНАЛЫ ВЫКЛЮЧЕНЫ"
    )


async def help_command(update, context):

    await update.message.reply_text(
        "GOLD AI PRO 8.0\n\n"
        "/start — запуск\n"
        "/signal — BUY / SELL / WAIT\n"
        "/impulse — сильное движение\n"
        "/status — состояние\n"
        "/auto_on — включить автосигналы\n"
        "/auto_off — выключить автосигналы\n\n"
        "Новости бот читает сам и отдельно "
        "в Telegram не отправляет."
    )


# =========================================================
# AUTOMATIC SIGNALS
# =========================================================

async def auto_signal_job(context):

    global LAST_SIGNAL_KEY

    if not AUTO_ALERTS:
        return

    try:

        data = await asyncio.to_thread(
            analyze_market
        )

        direction = data["direction"]

        # Automatic alerts only for BUY / SELL
        if direction == "WAIT":
            return

        key = (
            direction,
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

        log.exception(
            "Automatic signal error"
        )


# =========================================================
# START BOT
# =========================================================

def main():

    if not BOT_TOKEN:

        raise RuntimeError(
            "BOT_TOKEN отсутствует в Render Environment"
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

    log.info(
        "GOLD AI PRO 8.0 STARTED | SYMBOL=%s",
        SYMBOL
    )

    application.run_polling(
        drop_pending_updates=True
    )


if __name__ == "__main__":
    main()
