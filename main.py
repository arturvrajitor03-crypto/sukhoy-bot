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
from telegram.ext import Application, CommandHandler, ContextTypes

# =========================================================
# GOLD AI PRO 8.1 ELITE — BYBIT PUBLIC MARKET DATA
# No Bybit API key is needed for public candles.
# =========================================================

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
BYBIT_SYMBOL = os.getenv("BYBIT_SYMBOL", "XAUUSDT").strip().upper()
BYBIT_CATEGORY = os.getenv("BYBIT_CATEGORY", "linear").strip().lower()
BYBIT_BASE_URL = os.getenv("BYBIT_BASE_URL", "https://api.bytick.com").rstrip("/")

SCAN_INTERVAL = max(60, int(os.getenv("SCAN_INTERVAL", "300")))
MIN_SIGNAL_STRENGTH = int(os.getenv("MIN_SIGNAL_STRENGTH", "70"))
AUTO_ALERTS = os.getenv("AUTO_ALERTS", "true").lower() in ("1", "true", "yes", "on")

CHAT_IDS = set()
LAST_SIGNAL_KEY = None
NEWS_CACHE = None
LAST_NEWS_CHECK = 0
INSTRUMENT_CHECKED = False

logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(message)s")
log = logging.getLogger("GOLD_AI_PRO")

SESSION = requests.Session()
SESSION.headers.update({"User-Agent": "GOLD-AI-PRO/8.1"})


# ---------------- HEALTH SERVER FOR RENDER ----------------

class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        body = b"GOLD AI PRO 8.1 ELITE ONLINE"
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


def start_health_server():
    port = int(os.environ.get("PORT", "10000"))
    HTTPServer(("0.0.0.0", port), HealthHandler).serve_forever()


threading.Thread(target=start_health_server, daemon=True).start()


# ---------------- BYBIT MARKET DATA ----------------

def bybit_get(path, params):
    # Bybit documents api.bytick.com as an alternative mainnet endpoint.
    # Try the configured endpoint first, then the other official global endpoint.
    endpoints = [BYBIT_BASE_URL]
    for candidate in ("https://api.bytick.com", "https://api.bybit.com"):
        if candidate not in endpoints:
            endpoints.append(candidate)

    errors = []
    for base_url in endpoints:
        url = f"{base_url}{path}"
        try:
            response = SESSION.get(url, params=params, timeout=20)

            if response.status_code == 403:
                body = (response.text or "").strip().replace("\\n", " ")[:450]
                errors.append(f"{base_url}: HTTP 403 Forbidden; body={body or '[empty]'}")
                log.warning("Bybit endpoint blocked: %s | %s", base_url, body[:200])
                continue

            response.raise_for_status()
            try:
                payload = response.json()
            except ValueError:
                errors.append(
                    f"{base_url}: ответ не JSON: {(response.text or '')[:250]}"
                )
                continue

            if payload.get("retCode") != 0:
                raise RuntimeError(
                    f"Bybit API {payload.get('retCode')}: "
                    f"{payload.get('retMsg', 'unknown error')}"
                )

            log.info("Bybit API connected: %s", base_url)
            return payload.get("result", {})

        except requests.RequestException as exc:
            detail = ""
            if getattr(exc, "response", None) is not None:
                detail = (exc.response.text or "")[:300]
            errors.append(f"{base_url}: {exc}; body={detail}")
            log.warning("Bybit request failed at %s: %s", base_url, exc)

    raise RuntimeError(
        "Не удалось подключиться к официальным API Bybit. "
        + " || ".join(errors)[:1100]
        + " Проверьте регион/IP Render и текст ответа. "
          "Если Bybit сообщает о запрещённом регионе/IP, не обходите ограничение."
    )


def validate_instrument():
    global INSTRUMENT_CHECKED
    if INSTRUMENT_CHECKED:
        return
    result = bybit_get(
        "/v5/market/instruments-info",
        {"category": BYBIT_CATEGORY, "symbol": BYBIT_SYMBOL}
    )
    items = result.get("list", [])
    if not items:
        raise RuntimeError(
            f"Bybit не нашёл {BYBIT_SYMBOL} в категории {BYBIT_CATEGORY}. "
            "Проверьте название инструмента в Bybit."
        )
    item = items[0]
    if item.get("status") != "Trading":
        raise RuntimeError(
            f"{BYBIT_SYMBOL}: статус Bybit — {item.get('status')}, торговля недоступна."
        )
    INSTRUMENT_CHECKED = True
    log.info("Bybit instrument confirmed: %s | %s", BYBIT_SYMBOL, item.get("status"))


def download_candles(interval):
    validate_instrument()
    result = bybit_get(
        "/v5/market/kline",
        {
            "category": BYBIT_CATEGORY,
            "symbol": BYBIT_SYMBOL,
            "interval": str(interval),
            "limit": 300,
        }
    )
    rows = result.get("list", [])
    if len(rows) < 210:
        raise RuntimeError(f"Bybit вернул мало свечей для {interval}: {len(rows)}")

    # Bybit returns newest candle first. Sort oldest -> newest.
    df = pd.DataFrame(
        rows,
        columns=["start_ms", "open", "high", "low", "close", "volume", "turnover"]
    )
    df["time"] = pd.to_datetime(df["start_ms"].astype("int64"), unit="ms", utc=True)
    for col in ("open", "high", "low", "close", "volume"):
        df[col] = pd.to_numeric(df[col], errors="coerce")
    df = df.dropna(subset=["open", "high", "low", "close"])
    df = df.sort_values("time").drop_duplicates("time").reset_index(drop=True)
    if len(df) < 210:
        raise RuntimeError(f"После проверки осталось мало свечей: {len(df)}")
    return df


# ---------------- INDICATORS ----------------

def calculate_indicators(df):
    df = df.copy()
    close = df["close"]

    df["ema20"] = close.ewm(span=20, adjust=False).mean()
    df["ema50"] = close.ewm(span=50, adjust=False).mean()
    df["ema200"] = close.ewm(span=200, adjust=False).mean()

    delta = close.diff()
    gain = delta.clip(lower=0)
    loss = -delta.clip(upper=0)
    avg_gain = gain.ewm(alpha=1 / 14, adjust=False).mean()
    avg_loss = loss.ewm(alpha=1 / 14, adjust=False).mean()
    rs = avg_gain / avg_loss.replace(0, float("nan"))
    df["rsi"] = (100 - (100 / (1 + rs))).fillna(50)

    ema12 = close.ewm(span=12, adjust=False).mean()
    ema26 = close.ewm(span=26, adjust=False).mean()
    df["macd"] = ema12 - ema26
    df["macd_signal"] = df["macd"].ewm(span=9, adjust=False).mean()

    prev_close = close.shift(1)
    tr = pd.concat(
        [
            df["high"] - df["low"],
            (df["high"] - prev_close).abs(),
            (df["low"] - prev_close).abs(),
        ],
        axis=1,
    ).max(axis=1)
    df["atr"] = tr.ewm(alpha=1 / 14, adjust=False).mean()
    return df


def get_timeframe_data(interval, minutes, max_age_minutes):
    df = calculate_indicators(download_candles(interval))

    # Ignore the currently forming candle; use last fully closed candle.
    row = df.iloc[-2]
    candle_end = row["time"].timestamp() + minutes * 60
    age_minutes = (time.time() - candle_end) / 60

    if age_minutes < -2:
        raise ValueError(f"Некорректное время свечи {interval}: {age_minutes:.1f} мин.")
    if age_minutes > max_age_minutes:
        raise ValueError(
            f"Данные {interval} устарели: {age_minutes:.1f} минут "
            f"(допуск {max_age_minutes})"
        )

    price = float(row["close"])
    rsi = float(row["rsi"])
    atr = float(row["atr"])
    if not all(math.isfinite(x) for x in (price, rsi, atr)) or atr <= 0:
        raise ValueError(f"Индикаторы {interval} некорректны")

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

    strength = int(max(buy, sell) / 5 * 100)
    return {
        "price": price, "rsi": rsi, "atr": atr,
        "direction": direction, "strength": strength,
        "age": age_minutes,
        "time": row["time"].strftime("%d.%m %H:%M UTC"),
    }


# ---------------- NEWS READER (INTERNAL ONLY) ----------------

NEWS_URLS = [
    "https://news.google.com/rss/search?q=gold+price+XAUUSD&hl=en-US&gl=US&ceid=US:en",
    "https://news.google.com/rss/search?q=Federal+Reserve+interest+rates+inflation&hl=en-US&gl=US&ceid=US:en",
    "https://news.google.com/rss/search?q=US+dollar+treasury+yields+economic+data&hl=en-US&gl=US&ceid=US:en",
]
BULLISH_WORDS = [
    "gold rises", "gold gains", "gold jumps", "gold climbs", "gold rebounds",
    "gold rally", "safe haven demand", "dollar weakens", "dollar falls",
    "dollar slides", "yields fall", "yields decline", "treasury yields drop",
    "rate cut", "fed cuts", "dovish fed", "geopolitical tensions",
    "war escalates", "central bank buying",
]
BEARISH_WORDS = [
    "gold falls", "gold drops", "gold slides", "gold tumbles", "gold declines",
    "gold selloff", "dollar strengthens", "dollar rises", "dollar gains",
    "yields rise", "yields climb", "treasury yields jump", "rate hike",
    "fed hikes", "hawkish fed", "strong jobs data", "payrolls beat",
    "inflation hotter", "higher than expected inflation",
]
HIGH_IMPACT_WORDS = [
    "federal reserve", "fed decision", "interest rate", "cpi", "inflation",
    "nonfarm payroll", "non-farm payroll", "nfp", "fomc", "powell",
    "unemployment", "pce", "treasury yields",
]


def read_news():
    global NEWS_CACHE, LAST_NEWS_CHECK
    now = time.time()
    if NEWS_CACHE is not None and now - LAST_NEWS_CHECK < 600:
        return NEWS_CACHE

    articles = []
    seen = set()
    for url in NEWS_URLS:
        try:
            response = SESSION.get(url, timeout=15)
            response.raise_for_status()
            root = ET.fromstring(response.content)
            for item in root.findall(".//item"):
                title = item.findtext("title", "").strip()
                pubdate = item.findtext("pubDate", "")
                if not title or title in seen:
                    continue
                seen.add(title)
                try:
                    published = parsedate_to_datetime(pubdate)
                    if published.tzinfo is None:
                        published = published.replace(tzinfo=timezone.utc)
                    if datetime.now(timezone.utc) - published.astimezone(timezone.utc) > timedelta(hours=36):
                        continue
                except Exception:
                    continue
                articles.append({"title": title, "published": published})
        except Exception as exc:
            log.warning("News source error: %s", exc)

    NEWS_CACHE = articles[:40]
    LAST_NEWS_CHECK = now
    return NEWS_CACHE


def analyze_news():
    articles = read_news()
    if not articles:
        return {
            "direction": "NEUTRAL", "strength": 0, "impact": "НЕИЗВЕСТНО",
            "count": 0, "reason": "Свежие новости не получены",
        }

    score = 0
    high_impact = 0
    bullish_count = 0
    bearish_count = 0

    for article in articles:
        title = article["title"].lower()
        article_score = sum(word in title for word in BULLISH_WORDS)
        article_score -= sum(word in title for word in BEARISH_WORDS)
        article_score = max(-1, min(1, article_score))
        score += article_score
        bullish_count += int(article_score > 0)
        bearish_count += int(article_score < 0)
        high_impact += int(any(word in title for word in HIGH_IMPACT_WORDS))

    direction = "BULLISH" if score >= 2 else "BEARISH" if score <= -2 else "NEUTRAL"
    strength = min(100, abs(score) * 15)
    impact = "ВЫСОКОЕ" if high_impact >= 3 else "СРЕДНЕЕ" if high_impact >= 1 else "НИЗКОЕ"
    reason = (
        "Положительный новостной уклон для золота" if direction == "BULLISH"
        else "Отрицательный новостной уклон для золота" if direction == "BEARISH"
        else "Нет единого направления новостей"
    )
    return {
        "direction": direction, "strength": strength, "impact": impact,
        "count": len(articles), "bullish": bullish_count,
        "bearish": bearish_count, "reason": reason,
    }


# ---------------- MARKET DECISION ----------------

def analyze_market():
    m5 = get_timeframe_data("5", 5, 25)
    m15 = get_timeframe_data("15", 15, 45)
    h1 = get_timeframe_data("60", 60, 180)
    news = analyze_news()

    directions = [m5["direction"], m15["direction"], h1["direction"]]
    technical = "BUY" if directions == ["BUY"] * 3 else "SELL" if directions == ["SELL"] * 3 else "WAIT"
    strength = min(m5["strength"], m15["strength"], h1["strength"])
    final_direction = technical

    if technical == "BUY" and news["direction"] == "BEARISH" and news["strength"] >= 30:
        final_direction = "WAIT"
    elif technical == "SELL" and news["direction"] == "BULLISH" and news["strength"] >= 30:
        final_direction = "WAIT"
    if strength < MIN_SIGNAL_STRENGTH:
        final_direction = "WAIT"

    entry = m15["price"]
    atr = m15["atr"]
    sl = tp1 = tp2 = tp3 = None
    if final_direction == "BUY":
        sl, tp1, tp2, tp3 = entry - atr * 1.5, entry + atr, entry + atr * 2, entry + atr * 3
    elif final_direction == "SELL":
        sl, tp1, tp2, tp3 = entry + atr * 1.5, entry - atr, entry - atr * 2, entry - atr * 3

    return {
        "direction": final_direction, "technical": technical,
        "strength": strength, "price": entry, "entry": entry,
        "sl": sl, "tp1": tp1, "tp2": tp2, "tp3": tp3,
        "atr": atr, "m5": m5, "m15": m15, "h1": h1, "news": news,
    }


# ---------------- IMAGE CARD ----------------

def get_font(size):
    for path in (
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/liberation2/LiberationSans-Bold.ttf",
    ):
        try:
            return ImageFont.truetype(path, size)
        except Exception:
            pass
    return ImageFont.load_default()


def create_card(title, lines, color):
    width = 1080
    height = max(1100, 260 + len(lines) * 78)
    image = Image.new("RGB", (width, height), (8, 15, 28))
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle(
        (30, 30, width - 30, height - 30), radius=35,
        fill=(17, 27, 45), outline=color, width=6
    )
    draw.text((70, 75), title, font=get_font(57), fill=color)
    y = 180
    for line in lines:
        draw.text((70, y), line, font=get_font(30), fill=(245, 247, 255))
        y += 72
    draw.text((70, height - 105), "GOLD AI PRO 8.1 ELITE | BYBIT",
              font=get_font(27), fill=(150, 170, 195))
    output = io.BytesIO()
    image.save(output, format="PNG")
    output.seek(0)
    output.name = "gold_ai_pro.png"
    return output


async def send_card(bot, chat_id, title, lines, color):
    await bot.send_photo(chat_id=chat_id, photo=create_card(title, lines, color))


# ---------------- SIGNAL MESSAGE ----------------

async def send_signal(bot, chat_id, data=None):
    try:
        if data is None:
            data = await asyncio.to_thread(analyze_market)

        direction = data["direction"]
        news = data["news"]
        if direction == "BUY":
            title, color = "🟢 BUY — ПОКУПКА", (0, 220, 120)
        elif direction == "SELL":
            title, color = "🔴 SELL — ПРОДАЖА", (245, 65, 75)
        else:
            title, color = "🟡 WAIT — ОЖИДАНИЕ", (245, 190, 50)

        news_text = (
            "ПОЗИТИВНЫЕ ДЛЯ ЗОЛОТА" if news["direction"] == "BULLISH"
            else "НЕГАТИВНЫЕ ДЛЯ ЗОЛОТА" if news["direction"] == "BEARISH"
            else "НЕЙТРАЛЬНЫЕ / СМЕШАННЫЕ"
        )
        lines = [
            "━━━━━━━━━━━━━━━━━━━━",
            f"💰 ЦЕНА BYBIT: {data['price']:.2f}",
            f"🎯 СИЛА МОДЕЛИ: {data['strength']}/100",
            f"📊 ATR M15: {data['atr']:.2f}",
            "━━━━━━━━━━━━━━━━━━━━",
            "📡 ТЕХНИЧЕСКИЙ АНАЛИЗ",
            f"M5: {data['m5']['direction']} | RSI {data['m5']['rsi']:.1f}",
            f"M15: {data['m15']['direction']} | RSI {data['m15']['rsi']:.1f}",
            f"H1: {data['h1']['direction']} | RSI {data['h1']['rsi']:.1f}",
            "━━━━━━━━━━━━━━━━━━━━",
            "📰 ВНУТРЕННИЙ АНАЛИЗ НОВОСТЕЙ",
            f"ВЛИЯНИЕ: {news_text}",
            f"СИЛА УКЛОНА: {news['strength']}/100",
            f"РИСК СОБЫТИЙ: {news['impact']}",
            f"МАТЕРИАЛОВ: {news['count']}",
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
            if data["technical"] != "WAIT" and news["direction"] != "NEUTRAL":
                lines.append("⚠️ ВОЗМОЖЕН КОНФЛИКТ НОВОСТЕЙ И ГРАФИКА")

        lines += [
            "━━━━━━━━━━━━━━━━━━━━",
            f"ИСТОЧНИК: BYBIT {BYBIT_SYMBOL} ({BYBIT_CATEGORY})",
            "ЦЕНА КОНТРАКТА BYBIT; МОЖЕТ ОТЛИЧАТЬСЯ ОТ ЦЕНЫ БРОКЕРА",
            "СИГНАЛ НЕ ГАРАНТИРУЕТ ПРИБЫЛЬ",
        ]
        await send_card(bot, chat_id, title, lines, color)

    except Exception as exc:
        log.exception("Signal error")
        await bot.send_message(
            chat_id=chat_id,
            text=(
                "🟡 GOLD AI PRO 8.1 — WAIT\n\n"
                "❌ НЕТ СВЕЖИХ НАДЁЖНЫХ ДАННЫХ\n\n"
                f"ПРИЧИНА: {str(exc)[:500]}\n\n"
                "Бот не будет выдавать сигнал по старой цене."
            ),
        )


# ---------------- IMPULSE ----------------

def detect_impulse():
    df = calculate_indicators(download_candles("5"))
    candle = df.iloc[-2]
    previous = df.iloc[-3]
    candle_end = candle["time"].timestamp() + 300
    age = (time.time() - candle_end) / 60
    if age < -2 or age > 25:
        raise ValueError(f"Свеча импульса устарела: {age:.1f} минут")

    price = float(candle["close"])
    movement = price - float(previous["close"])
    candle_range = float(candle["high"] - candle["low"])
    atr = float(candle["atr"])
    if not math.isfinite(atr) or atr <= 0:
        raise ValueError("ATR недоступен")
    ratio = candle_range / atr
    if ratio < 1.5:
        return None
    direction = "ВВЕРХ 📈" if movement > 0 else "ВНИЗ 📉"
    return {"price": price, "direction": direction, "strength": ratio, "movement": movement}


# ---------------- TELEGRAM COMMANDS ----------------

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    CHAT_IDS.add(update.effective_chat.id)
    await update.message.reply_text(
        "🥇 GOLD AI PRO 8.1 ELITE\n"
        "━━━━━━━━━━━━━━━━━━━━\n\n"
        "🟢 БОТ ЗАПУЩЕН\n"
        "📡 ИСТОЧНИК: BYBIT PUBLIC API\n"
        f"💰 ИНСТРУМЕНТ: {BYBIT_SYMBOL}\n"
        "📊 АНАЛИЗ: M5 / M15 / H1\n"
        "📰 НОВОСТИ АНАЛИЗИРУЮТСЯ ВНУТРИ\n\n"
        "/signal — ТОРГОВЫЙ СИГНАЛ\n"
        "/impulse — ПРОВЕРИТЬ ИМПУЛЬС\n"
        "/status — СОСТОЯНИЕ БОТА\n"
        "/auto_on — АВТОСИГНАЛЫ ВКЛ\n"
        "/auto_off — АВТОСИГНАЛЫ ВЫКЛ\n"
        "/help — ПОМОЩЬ\n\n"
        "Новости отдельно не отправляются."
    )


async def signal_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    CHAT_IDS.add(update.effective_chat.id)
    await update.message.reply_text(
        f"🔍 GOLD AI PRO 8.1\nПОЛУЧАЮ СВЕЧИ BYBIT {BYBIT_SYMBOL}...\n"
        "ПРОВЕРЯЮ M5 / M15 / H1 И НОВОСТИ..."
    )
    await send_signal(context.bot, update.effective_chat.id)


async def impulse_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    CHAT_IDS.add(update.effective_chat.id)
    try:
        data = await asyncio.to_thread(detect_impulse)
        if data is None:
            await update.message.reply_text("⚡ BIG IMPULSE\n\n🟡 СИЛЬНОГО ИМПУЛЬСА НЕТ")
            return
        news = await asyncio.to_thread(analyze_news)
        lines = [
            f"🚀 ДВИЖЕНИЕ: {data['direction']}",
            f"💰 ЦЕНА: {data['price']:.2f}",
            f"📊 СИЛА: {data['strength']:.2f} ATR",
            f"📈 ИЗМЕНЕНИЕ: {data['movement']:.2f}",
            f"📰 НОВОСТИ: {news['direction']}",
            f"⚠️ РИСК: {news['impact']}",
            f"ИСТОЧНИК: BYBIT {BYBIT_SYMBOL}",
        ]
        await send_card(context.bot, update.effective_chat.id, "⚡ BIG IMPULSE", lines, (255, 170, 35))
    except Exception as exc:
        await update.message.reply_text(f"⚡ ИМПУЛЬС НЕ ПРОВЕРЕН\n{str(exc)[:350]}")


async def status_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "🥇 GOLD AI PRO 8.1 STATUS\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "🟢 TELEGRAM: ONLINE\n"
        "📡 SOURCE: BYBIT V5 PUBLIC API\n"
        f"💰 SYMBOL: {BYBIT_SYMBOL}\n"
        f"📂 CATEGORY: {BYBIT_CATEGORY}\n"
        f"🔔 AUTO ALERTS: {'ON' if AUTO_ALERTS else 'OFF'}\n"
        f"👥 CHATS: {len(CHAT_IDS)}\n"
        f"⏱ SCAN: {SCAN_INTERVAL} SEC\n"
        "📰 NEWS: INTERNAL ANALYSIS\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "Свежесть свечей проверяется при каждом анализе."
    )


async def auto_on(update: Update, context: ContextTypes.DEFAULT_TYPE):
    global AUTO_ALERTS
    AUTO_ALERTS = True
    CHAT_IDS.add(update.effective_chat.id)
    await update.message.reply_text("🔔 АВТОСИГНАЛЫ ВКЛЮЧЕНЫ")


async def auto_off(update: Update, context: ContextTypes.DEFAULT_TYPE):
    global AUTO_ALERTS
    AUTO_ALERTS = False
    await update.message.reply_text("🔕 АВТОСИГНАЛЫ ВЫКЛЮЧЕНЫ")


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "GOLD AI PRO 8.1 ELITE\n\n"
        "/start — запуск и регистрация чата\n"
        "/signal — BUY / SELL / WAIT\n"
        "/impulse — сильное движение\n"
        "/status — состояние\n"
        "/auto_on — включить автосигналы\n"
        "/auto_off — выключить автосигналы\n\n"
        "Новости бот анализирует сам и отдельно в Telegram не отправляет."
    )


# ---------------- AUTOMATIC SIGNALS ----------------

async def auto_signal_job(context: ContextTypes.DEFAULT_TYPE):
    global LAST_SIGNAL_KEY
    if not AUTO_ALERTS or not CHAT_IDS:
        return
    try:
        data = await asyncio.to_thread(analyze_market)
        if data["direction"] == "WAIT":
            return
        key = (data["direction"], data["m15"]["time"])
        if key == LAST_SIGNAL_KEY:
            return
        LAST_SIGNAL_KEY = key
        for chat_id in list(CHAT_IDS):
            await send_signal(context.bot, chat_id, data=data)
    except Exception:
        log.exception("Automatic signal error")


# ---------------- START ----------------

def main():
    if not BOT_TOKEN:
        raise RuntimeError("BOT_TOKEN отсутствует в Render Environment")

    application = Application.builder().token(BOT_TOKEN).build()
    application.add_handler(CommandHandler("start", start))
    application.add_handler(CommandHandler("signal", signal_command))
    application.add_handler(CommandHandler("impulse", impulse_command))
    application.add_handler(CommandHandler("status", status_command))
    application.add_handler(CommandHandler("auto_on", auto_on))
    application.add_handler(CommandHandler("auto_off", auto_off))
    application.add_handler(CommandHandler("help", help_command))

    if application.job_queue is None:
        raise RuntimeError("JobQueue не установлен. Проверь requirements.txt")

    application.job_queue.run_repeating(
        auto_signal_job, interval=SCAN_INTERVAL, first=30
    )
    log.info(
        "GOLD AI PRO 8.1 STARTED | BYBIT_SYMBOL=%s | CATEGORY=%s",
        BYBIT_SYMBOL, BYBIT_CATEGORY
    )
    application.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
