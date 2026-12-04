
import os
import json
import asyncio
import logging
import html
import xml.etree.ElementTree as ET

from datetime import datetime, timezone, timedelta
from email.utils import parsedate_to_datetime

import requests
import pandas as pd

from telegram import Update
from telegram.constants import ParseMode
from telegram.ext import (
    Application,
    ApplicationBuilder,
    CommandHandler,
    ContextTypes,
)

# =========================================================
# GOLD AI PRO ELITE — НАСТРОЙКИ
# =========================================================

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
SYMBOL = os.getenv("YAHOO_SYMBOL", "GC=F").strip()

PRICE_CHECK_SECONDS = int(os.getenv("PRICE_CHECK_SECONDS", "20"))
ANALYSIS_SECONDS = int(os.getenv("ANALYSIS_SECONDS", "60"))
NEWS_SECONDS = int(os.getenv("NEWS_SECONDS", "300"))

STATE_FILE = "gold_ai_state.json"

# Настройки импульса
IMPULSE_PERCENT = 0.08
IMPULSE_MIN_DOLLARS = 3.50
IMPULSE_COOLDOWN = 900

# Не анализировать слишком старые котировки
MAX_PRICE_AGE_MINUTES = 10

NEWS_URL = (
    "https://news.google.com/rss/search?"
    "q=(gold+OR+Federal+Reserve+OR+inflation+OR+"
    "US+dollar+OR+Treasury+yields)&hl=en-US&gl=US&ceid=US:en"
)

# =========================================================
# ЛОГИ
# =========================================================

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s"
)

logger = logging.getLogger("GOLD_AI_PRO")


# =========================================================
# СОХРАНЕНИЕ СОСТОЯНИЯ
# =========================================================

def load_state():
    default = {
        "subscribers": [],
        "last_signal_direction": "WAIT",
        "active_trade": None,
        "last_impulse_time": 0,
        "last_impulse_key": "",
        "seen_news": [],
    }

    try:
        if os.path.exists(STATE_FILE):
            with open(STATE_FILE, "r", encoding="utf-8") as file:
                saved = json.load(file)
            default.update(saved)

    except Exception as error:
        logger.error("Ошибка загрузки состояния: %s", error)

    return default


STATE = load_state()


def save_state():
    try:
        with open(STATE_FILE, "w", encoding="utf-8") as file:
            json.dump(
                STATE,
                file,
                ensure_ascii=False,
                indent=2
            )
    except Exception as error:
        logger.error("Ошибка сохранения: %s", error)


def get_subscribers():
    return list(set(STATE.get("subscribers", [])))


# =========================================================
# TELEGRAM — ОТПРАВКА СООБЩЕНИЙ
# =========================================================

async def send_all(app, message):
    for chat_id in get_subscribers():
        try:
            await app.bot.send_message(
                chat_id=chat_id,
                text=message,
                parse_mode=ParseMode.HTML,
                disable_notification=False
            )
        except Exception as error:
            logger.error(
                "Ошибка Telegram для %s: %s",
                chat_id,
                error
            )


# =========================================================
# ФОРМАТИРОВАНИЕ
# =========================================================

def price(value):
    return f"{float(value):,.2f}"


def utc_time(value=None):
    if value is None:
        value = datetime.now(timezone.utc)

    return value.strftime("%d.%m.%Y %H:%M UTC")


# =========================================================
# ПОЛУЧЕНИЕ ДАННЫХ YAHOO FINANCE
# =========================================================

def get_candles(interval="15m", period="1mo"):
    url = (
        "https://query1.finance.yahoo.com/v8/finance/chart/"
        + SYMBOL
    )

    params = {
        "range": period,
        "interval": interval,
        "events": "history",
    }

    headers = {
        "User-Agent": "Mozilla/5.0"
    }

    response = requests.get(
        url,
        params=params,
        headers=headers,
        timeout=20
    )

    response.raise_for_status()

    data = response.json()
    chart = data.get("chart", {})
    results = chart.get("result")

    if not results:
        raise ValueError("Yahoo Finance не вернул котировки")

    item = results[0]

    timestamps = item.get("timestamp", [])
    quote = item["indicators"]["quote"][0]

    df = pd.DataFrame({
        "open": quote.get("open", []),
        "high": quote.get("high", []),
        "low": quote.get("low", []),
        "close": quote.get("close", []),
        "volume": quote.get("volume", []),
    })

    if len(df) != len(timestamps):
        raise ValueError("Неполные данные свечей")

    df["time"] = pd.to_datetime(
        timestamps,
        unit="s",
        utc=True
    )

    df = df.dropna(
        subset=["open", "high", "low", "close"]
    )

    df = df.sort_values("time").reset_index(drop=True)

    if len(df) < 30:
        raise ValueError("Недостаточно данных для анализа")

    return df


# =========================================================
# ИНДИКАТОРЫ
# =========================================================

def add_indicators(df):
    df = df.copy()

    df["ema20"] = df["close"].ewm(
        span=20,
        adjust=False
    ).mean()

    df["ema50"] = df["close"].ewm(
        span=50,
        adjust=False
    ).mean()

    delta = df["close"].diff()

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

    ema12 = df["close"].ewm(
        span=12,
        adjust=False
    ).mean()

    ema26 = df["close"].ewm(
        span=26,
        adjust=False
    ).mean()

    df["macd"] = ema12 - ema26

    df["macd_signal"] = df["macd"].ewm(
        span=9,
        adjust=False
    ).mean()

    previous_close = df["close"].shift(1)

    true_range = pd.concat(
        [
            df["high"] - df["low"],
            (df["high"] - previous_close).abs(),
            (df["low"] - previous_close).abs(),
        ],
        axis=1
    ).max(axis=1)

    df["atr"] = true_range.ewm(
        alpha=1 / 14,
        adjust=False
    ).mean()

    return df


# =========================================================
# АНАЛИЗ РЫНКА
# =========================================================

def analyze_market():
    m5 = add_indicators(get_candles("5m", "5d"))
    m15 = add_indicators(get_candles("15m", "1mo"))
    h1 = add_indicators(get_candles("60m", "3mo"))

    if min(len(m5), len(m15), len(h1)) < 55:
        raise ValueError("Недостаточно свечей для индикаторов")

    # Последние завершённые свечи
    a = m5.iloc[-2]
    b = m15.iloc[-2]
    c = h1.iloc[-2]

    now = datetime.now(timezone.utc)

    if now - a["time"].to_pydatetime() > timedelta(minutes=20):
        raise ValueError("Данные M5 устарели")

    if now - b["time"].to_pydatetime() > timedelta(minutes=45):
        raise ValueError("Данные M15 устарели")

    if now - c["time"].to_pydatetime() > timedelta(hours=3):
        raise ValueError("Данные H1 устарели")

    buy_score = 0
    sell_score = 0

    # EMA M5
    if a["ema20"] > a["ema50"]:
        buy_score += 1
    elif a["ema20"] < a["ema50"]:
        sell_score += 1

    # EMA M15
    if b["ema20"] > b["ema50"]:
        buy_score += 2
    elif b["ema20"] < b["ema50"]:
        sell_score += 2

    # EMA H1
    if c["ema20"] > c["ema50"]:
        buy_score += 2
    elif c["ema20"] < c["ema50"]:
        sell_score += 2

    # RSI
    if 50 < b["rsi"] < 70:
        buy_score += 1

    if 30 < b["rsi"] < 50:
        sell_score += 1

    # MACD
    if b["macd"] > b["macd_signal"]:
        buy_score += 1
    elif b["macd"] < b["macd_signal"]:
        sell_score += 1

    # Цена относительно EMA20
    if b["close"] > b["ema20"]:
        buy_score += 1
    elif b["close"] < b["ema20"]:
        sell_score += 1

    direction = "WAIT"

    if buy_score >= 6 and buy_score >= sell_score + 2:
        direction = "BUY"

    elif sell_score >= 6 and sell_score >= buy_score + 2:
        direction = "SELL"

    atr = float(b["atr"])

    if pd.isna(atr) or atr <= 0:
        raise ValueError("ATR пока недоступен")

    return {
        "direction": direction,
        "price": float(b["close"]),
        "atr": atr,
        "rsi": float(b["rsi"]),
        "buy_score": buy_score,
        "sell_score": sell_score,
        "ema_m15": float(b["ema20"]),
        "macd": float(b["macd"]),
        "macd_signal": float(b["macd_signal"]),
        "time": b["time"].to_pydatetime(),
    }


# =========================================================
# СОЗДАНИЕ BUY / SELL
# =========================================================

def create_trade(result):
    direction = result["direction"]
    entry = result["price"]

    # Расстояние стопа зависит от ATR
    risk = max(result["atr"] * 1.3, 3.0)

    if direction == "BUY":
        sl = entry - risk
        tp1 = entry + risk
        tp2 = entry + risk * 1.8
        tp3 = entry + risk * 2.6

    else:
        sl = entry + risk
        tp1 = entry - risk
        tp2 = entry - risk * 1.8
        tp3 = entry - risk * 2.6

    return {
        "direction": direction,
        "entry": entry,
        "sl": sl,
        "tp1": tp1,
        "tp2": tp2,
        "tp3": tp3,
        "hit": [],
        "reversal_warned": False,
        "created": utc_time(),
    }


def signal_message(trade, result):
    if trade["direction"] == "BUY":
        title = "🟢 <b>BUY — ПОКУПКА ЗОЛОТА</b> ⬆️"
        direction = "📈 ВОЗМОЖНОЕ ДВИЖЕНИЕ ВВЕРХ"
    else:
        title = "🔴 <b>SELL — ПРОДАЖА ЗОЛОТА</b> ⬇️"
        direction = "📉 ВОЗМОЖНОЕ ДВИЖЕНИЕ ВНИЗ"

    return (
        "👑 <b>GOLD AI PRO ELITE</b>\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"{title}\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"💰 <b>ENTRY:</b> {price(trade['entry'])}\n\n"
        f"🛑 <b>STOP LOSS:</b> {price(trade['sl'])}\n\n"
        f"🎯 <b>TP1:</b> {price(trade['tp1'])}\n"
        f"🎯 <b>TP2:</b> {price(trade['tp2'])}\n"
        f"🏆 <b>TP3:</b> {price(trade['tp3'])}\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"📊 M15 RSI: {result['rsi']:.1f}\n"
        f"📈 BUY score: {result['buy_score']}/8\n"
        f"📉 SELL score: {result['sell_score']}/8\n"
        f"🕒 Свеча: {utc_time(result['time'])}\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"{direction}\n"
        "⚠️ Это технический сигнал, не гарантия движения."
    )


# =========================================================
# ПРОВЕРКА ДОСТИЖЕНИЯ TP И STOP LOSS
# =========================================================

async def check_trade_levels(app, current_price):
    trade = STATE.get("active_trade")

    if not trade:
        return

    direction = trade["direction"]
    entry = trade["entry"]

    # Сначала проверяем Stop Loss
    stop_hit = (
        current_price <= trade["sl"]
        if direction == "BUY"
        else current_price >= trade["sl"]
    )

    if stop_hit:
        await send_all(
            app,
            "🛑 <b>STOP LOSS ДОСТИГНУТ</b>\n"
            "━━━━━━━━━━━━━━━━━━\n"
            f"Направление: {direction}\n"
            f"💰 Цена: {price(current_price)}\n"
            f"🛑 Уровень SL: {price(trade['sl'])}\n"
            "⚠️ Сценарий сделки нарушен."
        )

        STATE["active_trade"] = None
        save_state()
        return

    targets = [
        ("TP1", trade["tp1"], "🎯"),
        ("TP2", trade["tp2"], "🎯"),
        ("TP3", trade["tp3"], "🏆"),
    ]

    for name, target, emoji in targets:
        if name in trade.get("hit", []):
            continue

        reached = (
            current_price >= target
            if direction == "BUY"
            else current_price <= target
        )

        if reached:
            trade.setdefault("hit", []).append(name)

            await send_all(
                app,
                f"👑 <b>GOLD AI PRO ELITE</b>\n"
                "━━━━━━━━━━━━━━━━━━\n"
                f"{emoji} <b>{name} ДОСТИГНУТ!</b>\n"
                f"Направление: {direction}\n"
                f"💰 Цена сейчас: {price(current_price)}\n"
                f"🎯 Цель: {price(target)}\n"
                "━━━━━━━━━━━━━━━━━━\n"
                "🔔 Проверь сделку и риск."
            )

            save_state()

    if "TP3" in trade.get("hit", []):
        STATE["active_trade"] = None
        save_state()


# =========================================================
# ПРЕДУПРЕЖДЕНИЕ О РАЗВОРОТЕ
# =========================================================

async def check_reversal(app, result):
    trade = STATE.get("active_trade")

    if not trade or trade.get("reversal_warned"):
        return

    old_direction = trade["direction"]
    new_direction = result["direction"]

    if new_direction == "WAIT" or new_direction == old_direction:
        return

    opposite_score = (
        result["sell_score"]
        if old_direction == "BUY"
        else result["buy_score"]
    )

    if opposite_score < 6:
        return

    trade["reversal_warned"] = True
    save_state()

    await send_all(
        app,
        "⚠️ <b>ВНИМАНИЕ — ВОЗМОЖНЫЙ РАЗВОРОТ!</b>\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"Старая позиция: {old_direction}\n"
        f"Новое направление анализа: {new_direction}\n"
        f"💰 Цена: {price(result['price'])}\n"
        f"📊 Противоположный score: {opposite_score}/8\n"
        "━━━━━━━━━━━━━━━━━━\n"
        "⚠️ Тренд может измениться.\n"
        "Проверь позицию и Stop Loss."
    )


# =========================================================
# МОНИТОРИНГ БОЛЬШОГО ИМПУЛЬСА
# =========================================================

async def check_impulse(app):
    df = await asyncio.to_thread(
        get_candles,
        "1m",
        "1d"
    )

    if len(df) < 5:
        return

    last = df.iloc[-1]
    old = df.iloc[-4]

    now = datetime.now(timezone.utc)

    if now - last["time"].to_pydatetime() > timedelta(
        minutes=MAX_PRICE_AGE_MINUTES
    ):
        return

    current = float(last["close"])
    previous = float(old["close"])

    change = current - previous
    percent = abs(change / previous) * 100

    if (
        abs(change) < IMPULSE_MIN_DOLLARS
        and percent < IMPULSE_PERCENT
    ):
        return

    direction = "UP" if change > 0 else "DOWN"

    key = f"{direction}_{last['time']}"

    if key == STATE.get("last_impulse_key"):
        return

    if (
        now.timestamp() - STATE.get("last_impulse_time", 0)
        < IMPULSE_COOLDOWN
    ):
        return

    STATE["last_impulse_key"] = key
    STATE["last_impulse_time"] = now.timestamp()
    save_state()

    if direction == "UP":
        message = (
            "🚀 <b>BIG IMPULSE UP — СИЛЬНЫЙ РОСТ!</b>\n"
            "━━━━━━━━━━━━━━━━━━\n"
            "🟢 ⬆️ ⬆️ ⬆️\n"
            f"💰 Цена: {price(current)}\n"
            f"📈 Изменение: +{price(change)}$\n"
            f"⚡ Движение: {percent:.3f}%\n"
            "━━━━━━━━━━━━━━━━━━\n"
            "🔥 Золото резко движется вверх.\n"
            "⚠️ Не входи без подтверждения."
        )
    else:
        message = (
            "🔻 <b>BIG IMPULSE DOWN — СИЛЬНОЕ ПАДЕНИЕ!</b>\n"
            "━━━━━━━━━━━━━━━━━━\n"
            "🔴 ⬇️ ⬇️ ⬇️\n"
            f"💰 Цена: {price(current)}\n"
            f"📉 Изменение: {price(change)}$\n"
            f"⚡ Движение: {percent:.3f}%\n"
            "━━━━━━━━━━━━━━━━━━\n"
            "🔥 Золото резко движется вниз.\n"
            "⚠️ Не входи без подтверждения."
        )

    await send_all(app, message)

    # Одновременно проверяем TP и SL
    await check_trade_levels(app, current)


# =========================================================
# НОВОСТИ
# =========================================================

def get_news():
    response = requests.get(
        NEWS_URL,
        headers={"User-Agent": "Mozilla/5.0"},
        timeout=20
    )

    response.raise_for_status()

    root = ET.fromstring(response.content)

    items = []

    for item in root.findall(".//item"):
        title = item.findtext("title", default="").strip()
        link = item.findtext("link", default="").strip()
        pub_date = item.findtext("pubDate", default="").strip()

        if not title:
            continue

        try:
            published = parsedate_to_datetime(pub_date)

            if published.tzinfo is None:
                published = published.replace(tzinfo=timezone.utc)
            else:
                published = published.astimezone(timezone.utc)

        except Exception:
            continue

        if datetime.now(timezone.utc) - published > timedelta(hours=24):
            continue

        items.append({
            "title": title,
            "link": link,
            "published": published,
        })

    return items


def classify_news(title):
    text = title.lower()

    bullish_words = [
        "fed cuts",
        "rate cut",
        "dovish",
        "dollar falls",
        "dollar weakens",
        "yields fall",
        "gold rises",
        "gold jumps",
        "geopolitical tensions",
        "safe haven demand",
    ]

    bearish_words = [
        "rate hike",
        "hawkish",
        "dollar rises",
        "dollar strengthens",
        "yields rise",
        "gold falls",
        "gold drops",
        "inflation cools",
    ]

    bullish = sum(word in text for word in bullish_words)
    bearish = sum(word in text for word in bearish_words)

    if bullish > bearish:
        return "🟢 Возможное влияние: ЗОЛОТО ВВЕРХ ⬆️"

    if bearish > bullish:
        return "🔴 Возможное влияние: ЗОЛОТО ВНИЗ ⬇️"

    return "🟡 Влияние: НЕОДНОЗНАЧНО / НУЖНО ПОДТВЕРЖДЕНИЕ"


async def check_news(app):
    news = await asyncio.to_thread(get_news)

    seen = set(STATE.get("seen_news", []))

    for item in news:
        title = item["title"]
        link = item["link"]

        news_id = link or title

        if news_id in seen:
            continue

        seen.add(news_id)

        safe_title = html.escape(title)
        influence = classify_news(title)

        message = (
            "👑 <b>GOLD AI PRO — NEWS ALERT</b>\n"
            "━━━━━━━━━━━━━━━━━━\n"
            "📰 <b>ВАЖНАЯ НОВОСТЬ</b>\n\n"
            f"🌍 {safe_title}\n\n"
            f"{influence}\n\n"
            f"⏰ Время: {utc_time(item['published'])}\n"
            "━━━━━━━━━━━━━━━━━━\n"
            "⚠️ Направление реакции предварительное. "
            "Проверь фактическую реакцию цены."
        )

        if link:
            message += f'\n<a href="{html.escape(link, quote=True)}">Источник новости</a>'

        await send_all(app, message)

    STATE["seen_news"] = list(seen)[-150:]
    save_state()


# =========================================================
# ЦИКЛ АНАЛИЗА СИГНАЛОВ
# =========================================================

async def analysis_loop(app):
    while True:
        try:
            if get_subscribers():
                result = await asyncio.to_thread(analyze_market)

                await check_reversal(app, result)

                direction = result["direction"]
                last_direction = STATE.get(
                    "last_signal_direction",
                    "WAIT"
                )

                if (
                    direction in ("BUY", "SELL")
                    and direction != last_direction
                ):
                    trade = create_trade(result)

                    STATE["active_trade"] = trade
                    STATE["last_signal_direction"] = direction

                    save_state()

                    await send_all(
                        app,
                        signal_message(trade, result)
                    )

        except Exception as error:
            logger.error("Ошибка анализа: %s", error)

        await asyncio.sleep(ANALYSIS_SECONDS)


# =========================================================
# ЦИКЛ МОНИТОРИНГА ЦЕНЫ И ИМПУЛЬСОВ
# =========================================================

async def price_loop(app):
    while True:
        try:
            if get_subscribers():
                await check_impulse(app)

        except Exception as error:
            logger.error("Ошибка мониторинга цены: %s", error)

        await asyncio.sleep(PRICE_CHECK_SECONDS)


# =========================================================
# ЦИКЛ НОВОСТЕЙ
# =========================================================

async def news_loop(app):
    while True:
        try:
            if get_subscribers():
                await check_news(app)

        except Exception as error:
            logger.error("Ошибка новостей: %s", error)

        await asyncio.sleep(NEWS_SECONDS)


# =========================================================
# TELEGRAM КОМАНДЫ
# =========================================================

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id

    if chat_id not in STATE["subscribers"]:
        STATE["subscribers"].append(chat_id)

    save_state()

    await update.message.reply_text(
        "👑 <b>GOLD AI PRO ELITE</b>\n"
        "━━━━━━━━━━━━━━━━━━\n"
        "🟢 <b>БОТ АКТИВЕН</b>\n\n"
        "📊 Анализ золота запущен.\n\n"
        "🟢 BUY — покупка\n"
        "🔴 SELL — продажа\n"
        "🎯 TP1 / TP2 / TP3 — цели\n"
        "🛑 STOP LOSS — стоп\n"
        "🚀 BIG IMPULSE — сильное движение\n"
        "📰 NEWS ALERT — новости\n"
        "⚠️ REVERSAL — возможный разворот\n\n"
        "━━━━━━━━━━━━━━━━━━\n"
        "Команды:\n"
        "/signal — анализ рынка\n"
        "/status — состояние бота\n"
        "/auto_off — выключить уведомления\n"
        "/auto_on — включить уведомления\n"
        "/help — помощь",
        parse_mode=ParseMode.HTML
    )


async def signal_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "🔍 <b>АНАЛИЗИРУЮ РЫНОК ЗОЛОТА...</b>",
        parse_mode=ParseMode.HTML
    )

    try:
        result = await asyncio.to_thread(analyze_market)

        if result["direction"] == "WAIT":
            message = (
                "⏳ <b>GOLD AI PRO — ОЖИДАНИЕ</b>\n"
                "━━━━━━━━━━━━━━━━━━\n"
                f"💰 Цена: {price(result['price'])}\n"
                f"📊 BUY score: {result['buy_score']}/8\n"
                f"📊 SELL score: {result['sell_score']}/8\n"
                "━━━━━━━━━━━━━━━━━━\n"
                "⚠️ Нет достаточного подтверждения BUY или SELL.\n"
                "Лучше дождаться нового сигнала."
            )
        else:
            trade = create_trade(result)
            message = signal_message(trade, result)

        await update.message.reply_text(
            message,
            parse_mode=ParseMode.HTML
        )

    except Exception as error:
        await update.message.reply_text(
            "⚠️ Не удалось получить свежие данные.\n"
            "Попробуй немного позже.\n\n"
            f"Причина: {html.escape(str(error))}"
        )


async def status_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    trade = STATE.get("active_trade")

    if trade:
        active = (
            f"📌 Активный сценарий: {trade['direction']}\n"
            f"💰 Entry: {price(trade['entry'])}\n"
            f"🛑 SL: {price(trade['sl'])}\n"
            f"🎯 TP1: {price(trade['tp1'])}\n"
            f"🎯 TP2: {price(trade['tp2'])}\n"
            f"🏆 TP3: {price(trade['tp3'])}\n"
            f"✅ Достигнутые цели: {', '.join(trade.get('hit', [])) or 'нет'}"
        )
    else:
        active = "📌 Активного сценария нет."

    await update.message.reply_text(
        "👑 <b>GOLD AI PRO — STATUS</b>\n"
        "━━━━━━━━━━━━━━━━━━\n"
        "🟢 Telegram: работает\n"
        f"👥 Подписчиков: {len(get_subscribers())}\n"
        f"📊 Источник: {html.escape(SYMBOL)}\n"
        f"🕒 Проверка цены: {PRICE_CHECK_SECONDS} сек.\n"
        f"🔍 Анализ: {ANALYSIS_SECONDS} сек.\n"
        f"📰 Новости: {NEWS_SECONDS} сек.\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"{active}\n"
        "━━━━━━━━━━━━━━━━━━\n"
        "⚠️ Доступность данных зависит от Yahoo Finance.",
        parse_mode=ParseMode.HTML
    )


async def auto_off(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id

    STATE["subscribers"] = [
        item for item in STATE["subscribers"]
        if item != chat_id
    ]

    save_state()

    await update.message.reply_text(
        "🔕 Уведомления выключены.\n"
        "Для повторного включения напиши /auto_on"
    )


async def auto_on(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id

    if chat_id not in STATE["subscribers"]:
        STATE["subscribers"].append(chat_id)

    save_state()

    await update.message.reply_text(
        "🔔 <b>УВЕДОМЛЕНИЯ ВКЛЮЧЕНЫ!</b>\n"
        "GOLD AI PRO снова отправляет оповещения.",
        parse_mode=ParseMode.HTML
    )


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "👑 <b>GOLD AI PRO ELITE — ПОМОЩЬ</b>\n\n"
        "/start — запуск\n"
        "/signal — ручной анализ\n"
        "/status — состояние\n"
        "/auto_on — включить уведомления\n"
        "/auto_off — выключить уведомления\n\n"
        "🟢 BUY — покупка\n"
        "🔴 SELL — продажа\n"
        "🎯 TP1 / TP2 / TP3 — цели\n"
        "🛑 SL — стоп-лосс\n"
        "🚀 IMPULSE — импульс\n"
        "📰 NEWS — новости\n"
        "⚠️ REVERSAL — возможный разворот",
        parse_mode=ParseMode.HTML
    )


# =========================================================
# ЗАПУСК ФОНОВЫХ ЦИКЛОВ
# =========================================================

async def post_init(app: Application):
    logger.info("GOLD AI PRO ELITE запущен")

    app.create_task(price_loop(app))
    app.create_task(analysis_loop(app))
    app.create_task(news_loop(app))


# =========================================================
# ЗАПУСК БОТА
# =========================================================

def main():
    if not BOT_TOKEN:
        raise RuntimeError(
            "Не задан BOT_TOKEN в Environment Variables"
        )

    app = (
        ApplicationBuilder()
        .token(BOT_TOKEN)
        .post_init(post_init)
        .build()
    )

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("signal", signal_command))
    app.add_handler(CommandHandler("status", status_command))
    app.add_handler(CommandHandler("auto_on", auto_on))
    app.add_handler(CommandHandler("auto_off", auto_off))
    app.add_handler(CommandHandler("help", help_command))

    logger.info("Запуск GOLD AI PRO ELITE...")

    app.run_polling(
        drop_pending_updates=True,
        allowed_updates=Update.ALL_TYPES
    )


if __name__ == "__main__":
    main()
