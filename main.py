
import os
import json
import time
import logging
import asyncio
import threading
from datetime import datetime, timezone, timedelta

import requests
import pandas as pd

from telegram import Update, ReplyKeyboardMarkup
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    ContextTypes,
    filters,
)

# ============================================================
# GOLD AI PRO 7.0 ELITE — SNIPER EDITION
# Русский интерфейс | BUY / SELL / WAIT
# ============================================================

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()

OWNER_ID = int(os.getenv("OWNER_TELEGRAM_ID", "8131803573"))

SYMBOL = os.getenv("YAHOO_SYMBOL", "GC=F").strip()

STATE_FILE = os.getenv("STATE_FILE", "gold_ai_state.json")

AUTO_INTERVAL = 300
TRACK_INTERVAL = 60
NEWS_INTERVAL = 300

MAX_DATA_AGE_MINUTES = 20
MIN_SCORE = 75

API_TIMEOUT = 15

logging.basicConfig(
    format="%(asctime)s | %(levelname)s | %(message)s",
    level=logging.INFO,
)

log = logging.getLogger("GOLD_AI_PRO_7")


# ============================================================
# СОСТОЯНИЕ
# ============================================================

state_lock = threading.Lock()

DEFAULT_STATE = {
    "signals": [],
    "trades": [],
    "last_auto_signal": "",
    "last_news_alert": "",
    "last_update": None,
}


def load_state():
    try:
        if os.path.exists(STATE_FILE):
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)

            result = DEFAULT_STATE.copy()
            result.update(data)
            return result

    except Exception:
        log.exception("Ошибка загрузки состояния")

    return DEFAULT_STATE.copy()


state = load_state()


def save_state():
    with state_lock:
        temp_file = STATE_FILE + ".tmp"

        try:
            with open(temp_file, "w", encoding="utf-8") as f:
                json.dump(
                    state,
                    f,
                    ensure_ascii=False,
                    indent=2,
                )

            os.replace(temp_file, STATE_FILE)

        except Exception:
            log.exception("Ошибка сохранения состояния")


# ============================================================
# TELEGRAM
# ============================================================

def keyboard():
    return ReplyKeyboardMarkup(
        [
            ["🎯 SNIPER", "📊 ПОЛНЫЙ АНАЛИЗ"],
            ["📈 BUY / SELL", "📰 ИМПУЛЬС"],
            ["📋 СТАТИСТИКА", "📂 ИСТОРИЯ"],
            ["ℹ️ ПОМОЩЬ"],
        ],
        resize_keyboard=True,
    )


async def send_message(bot, text):
    try:
        await bot.send_message(
            chat_id=OWNER_ID,
            text=text,
            parse_mode="HTML",
            disable_web_page_preview=True,
        )
    except Exception:
        log.exception("Ошибка отправки Telegram")


def owner_only(func):
    async def wrapper(update, context):
        user = update.effective_user

        if not user or user.id != OWNER_ID:
            if update.effective_message:
                await update.effective_message.reply_text(
                    "⛔ Доступ запрещён."
                )
            return

        return await func(update, context)

    return wrapper


# ============================================================
# ПОЛУЧЕНИЕ КОТИРОВОК YAHOO FINANCE
# ============================================================

def fetch_yahoo(interval, range_value):

    url = (
        "https://query1.finance.yahoo.com/v8/finance/chart/"
        + SYMBOL
    )

    params = {
        "interval": interval,
        "range": range_value,
        "events": "history",
    }

    headers = {
        "User-Agent": "Mozilla/5.0",
    }

    response = requests.get(
        url,
        params=params,
        headers=headers,
        timeout=API_TIMEOUT,
    )

    response.raise_for_status()

    payload = response.json()

    result = payload["chart"]["result"]

    if not result:
        raise ValueError("Yahoo не вернул данные")

    item = result[0]

    timestamps = item.get("timestamp", [])

    quote = item["indicators"]["quote"][0]

    df = pd.DataFrame({
        "Open": quote["open"],
        "High": quote["high"],
        "Low": quote["low"],
        "Close": quote["close"],
        "Volume": quote["volume"],
    })

    df["Time"] = pd.to_datetime(
        timestamps,
        unit="s",
        utc=True,
    )

    df = df.set_index("Time")

    df = df.dropna(
        subset=["Open", "High", "Low", "Close"]
    )

    return df.sort_index()


def get_market_data():

    m5 = fetch_yahoo("5m", "5d")
    m15 = fetch_yahoo("15m", "5d")
    h1 = fetch_yahoo("60m", "3mo")

    h4 = h1.resample("4h").agg({
        "Open": "first",
        "High": "max",
        "Low": "min",
        "Close": "last",
        "Volume": "sum",
    }).dropna()

    if min(len(m5), len(m15), len(h1), len(h4)) < 50:
        raise ValueError("Недостаточно свечей для анализа")

    return {
        "M5": m5,
        "M15": m15,
        "H1": h1,
        "H4": h4,
    }


# ============================================================
# ИНДИКАТОРЫ
# ============================================================

def calculate_indicators(df):

    df = df.copy()

    close = df["Close"]
    high = df["High"]
    low = df["Low"]

    df["EMA20"] = close.ewm(
        span=20,
        adjust=False,
    ).mean()

    df["EMA50"] = close.ewm(
        span=50,
        adjust=False,
    ).mean()

    df["EMA200"] = close.ewm(
        span=200,
        adjust=False,
    ).mean()

    delta = close.diff()

    gain = delta.clip(lower=0)
    loss = -delta.clip(upper=0)

    avg_gain = gain.ewm(
        alpha=1 / 14,
        adjust=False,
    ).mean()

    avg_loss = loss.ewm(
        alpha=1 / 14,
        adjust=False,
    ).mean()

    rs = avg_gain / avg_loss.replace(0, float("nan"))

    df["RSI"] = 100 - (100 / (1 + rs))

    df["RSI"] = df["RSI"].fillna(50)

    ema12 = close.ewm(
        span=12,
        adjust=False,
    ).mean()

    ema26 = close.ewm(
        span=26,
        adjust=False,
    ).mean()

    df["MACD"] = ema12 - ema26

    df["MACD_SIGNAL"] = df["MACD"].ewm(
        span=9,
        adjust=False,
    ).mean()

    previous_close = close.shift(1)

    tr = pd.concat(
        [
            high - low,
            (high - previous_close).abs(),
            (low - previous_close).abs(),
        ],
        axis=1,
    ).max(axis=1)

    df["ATR"] = tr.ewm(
        alpha=1 / 14,
        adjust=False,
    ).mean()

    typical_price = (
        high + low + close
    ) / 3

    volume = df["Volume"].fillna(0)

    cumulative_volume = volume.cumsum()

    cumulative_pv = (
        typical_price * volume
    ).cumsum()

    df["VWAP"] = (
        cumulative_pv /
        cumulative_volume.replace(0, float("nan"))
    )

    df["VWAP"] = df["VWAP"].fillna(close)

    return df.dropna()


# ============================================================
# СТРУКТУРА РЫНКА
# ============================================================

def market_structure(df):

    if len(df) < 30:
        return "НЕИЗВЕСТНО"

    recent = df.tail(30)

    highs = recent["High"]
    lows = recent["Low"]

    old_high = highs.iloc[:-5].max()
    old_low = lows.iloc[:-5].min()

    current_close = recent["Close"].iloc[-1]

    if current_close > old_high:
        return "BOS ВВЕРХ"

    if current_close < old_low:
        return "BOS ВНИЗ"

    last_high = highs.iloc[-1]
    last_low = lows.iloc[-1]

    if (
        last_high > highs.iloc[-2]
        and current_close < recent["Close"].iloc[-2]
    ):
        return "ВОЗМОЖНЫЙ CHOCH ВНИЗ"

    if (
        last_low < lows.iloc[-2]
        and current_close > recent["Close"].iloc[-2]
    ):
        return "ВОЗМОЖНЫЙ CHOCH ВВЕРХ"

    return "БОКОВОЕ ДВИЖЕНИЕ"


def detect_fvg(df):

    if len(df) < 5:
        return "НЕТ ДАННЫХ"

    a = df.iloc[-3]
    c = df.iloc[-1]

    if c["Low"] > a["High"]:
        return "БЫЧИЙ FVG"

    if c["High"] < a["Low"]:
        return "МЕДВЕЖИЙ FVG"

    return "FVG НЕ ОБНАРУЖЕН"


def detect_liquidity(df):

    recent = df.tail(20)

    high = recent["High"].iloc[:-1].max()
    low = recent["Low"].iloc[:-1].min()

    last = recent.iloc[-1]

    if (
        last["High"] > high
        and last["Close"] < high
    ):
        return "ВОЗМОЖНОЕ СНЯТИЕ ВЕРХНЕЙ ЛИКВИДНОСТИ"

    if (
        last["Low"] < low
        and last["Close"] > low
    ):
        return "ВОЗМОЖНОЕ СНЯТИЕ НИЖНЕЙ ЛИКВИДНОСТИ"

    return "ЛИКВИДНОСТЬ НЕ ПОДТВЕРЖДЕНА"


# ============================================================
# АНАЛИЗ ОДНОГО ТАЙМФРЕЙМА
# ============================================================

def timeframe_direction(df):

    row = df.iloc[-1]

    score = 0

    if row["EMA20"] > row["EMA50"]:
        score += 1
    else:
        score -= 1

    if row["EMA50"] > row["EMA200"]:
        score += 1
    else:
        score -= 1

    if row["Close"] > row["EMA20"]:
        score += 1
    else:
        score -= 1

    if row["MACD"] > row["MACD_SIGNAL"]:
        score += 1
    else:
        score -= 1

    if row["RSI"] > 52:
        score += 1
    elif row["RSI"] < 48:
        score -= 1

    if row["Close"] > row["VWAP"]:
        score += 1
    else:
        score -= 1

    if score >= 3:
        return "BUY", score

    if score <= -3:
        return "SELL", score

    return "NEUTRAL", score


# ============================================================
# ОСНОВНОЙ SNIPER ENGINE
# ============================================================

def analyze_market():

    market = get_market_data()

    analyzed = {
        key: calculate_indicators(value)
        for key, value in market.items()
    }

    m5 = analyzed["M5"]
    m15 = analyzed["M15"]
    h1 = analyzed["H1"]
    h4 = analyzed["H4"]

    current = m5.iloc[-1]

    price = float(current["Close"])
    atr = float(current["ATR"])

    if atr <= 0:
        raise ValueError("Некорректный ATR")

    last_time = m5.index[-1]

    age_minutes = (
        datetime.now(timezone.utc) - last_time.to_pydatetime()
    ).total_seconds() / 60

    directions = {}

    for name, df in analyzed.items():

        direction, score = timeframe_direction(df)

        directions[name] = {
            "direction": direction,
            "score": score,
        }

    buy_points = 0
    sell_points = 0

    weights = {
        "M5": 1,
        "M15": 2,
        "H1": 3,
        "H4": 3,
    }

    for name, result in directions.items():

        direction = result["direction"]
        weight = weights[name]

        if direction == "BUY":
            buy_points += weight

        elif direction == "SELL":
            sell_points += weight

    rsi = float(current["RSI"])

    structure = market_structure(m15)
    fvg = detect_fvg(m15)
    liquidity = detect_liquidity(m15)

    recent_atr = m5["ATR"].tail(50).mean()

    volatility_ratio = (
        atr / recent_atr if recent_atr else 1
    )

    action = "WAIT"

    score = 0

    reasons = []

    if buy_points > sell_points:
        candidate = "BUY"
        score = int(50 + (buy_points - sell_points) * 5)

    elif sell_points > buy_points:
        candidate = "SELL"
        score = int(50 + (sell_points - buy_points) * 5)

    else:
        candidate = "WAIT"
        score = 50

    score = min(score, 95)

    if candidate == "BUY":

        if directions["H1"]["direction"] == "BUY":
            reasons.append("H1 подтверждает BUY")

        if directions["H4"]["direction"] == "BUY":
            reasons.append("H4 подтверждает BUY")

        if 50 <= rsi <= 70:
            reasons.append("RSI подтверждает рост")

        if current["Close"] > current["VWAP"]:
            reasons.append("Цена выше VWAP")

        if structure == "BOS ВВЕРХ":
            reasons.append("Обнаружен BOS вверх")

        if buy_points >= 7 and sell_points <= 2:
            action = "BUY"

    elif candidate == "SELL":

        if directions["H1"]["direction"] == "SELL":
            reasons.append("H1 подтверждает SELL")

        if directions["H4"]["direction"] == "SELL":
            reasons.append("H4 подтверждает SELL")

        if 30 <= rsi <= 50:
            reasons.append("RSI подтверждает снижение")

        if current["Close"] < current["VWAP"]:
            reasons.append("Цена ниже VWAP")

        if structure == "BOS ВНИЗ":
            reasons.append("Обнаружен BOS вниз")

        if sell_points >= 7 and buy_points <= 2:
            action = "SELL"

    # Фильтр свежести котировок

    if age_minutes > MAX_DATA_AGE_MINUTES:
        action = "WAIT"
        reasons.append("УСТАРЕВШИЕ КОТИРОВКИ")

    # Фильтр экстремального RSI

    if action == "BUY" and rsi >= 78:
        action = "WAIT"
        reasons.append("BUY запрещён: перекупленность")

    if action == "SELL" and rsi <= 22:
        action = "WAIT"
        reasons.append("SELL запрещён: перепроданность")

    # Фильтр слишком высокой волатильности

    if volatility_ratio > 2.5:
        action = "WAIT"
        reasons.append("Слишком высокая волатильность")

    if score < MIN_SCORE:
        action = "WAIT"
        reasons.append("Недостаточная сила сигнала")

    if not reasons:
        reasons.append("Нет достаточного подтверждения")

    # Расчёт уровней

    if action == "BUY":

        entry = price
        sl = entry - atr * 1.5

        tp1 = entry + atr * 1.5
        tp2 = entry + atr * 2.5
        tp3 = entry + atr * 3.5

    elif action == "SELL":

        entry = price
        sl = entry + atr * 1.5

        tp1 = entry - atr * 1.5
        tp2 = entry - atr * 2.5
        tp3 = entry - atr * 3.5

    else:

        entry = price
        sl = None
        tp1 = None
        tp2 = None
        tp3 = None

    return {
        "action": action,
        "score": score,
        "price": price,
        "entry": entry,
        "sl": sl,
        "tp1": tp1,
        "tp2": tp2,
        "tp3": tp3,
        "atr": atr,
        "rsi": rsi,
        "age": age_minutes,
        "buy_points": buy_points,
        "sell_points": sell_points,
        "directions": directions,
        "structure": structure,
        "fvg": fvg,
        "liquidity": liquidity,
        "reasons": reasons,
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }


# ============================================================
# ФОРМАТИРОВАНИЕ СИГНАЛА
# ============================================================

def format_signal(data):

    action = data["action"]

    if action == "BUY":
        title = "🟢 BUY — ПОКУПКА"

    elif action == "SELL":
        title = "🔴 SELL — ПРОДАЖА"

    else:
        title = "🟡 WAIT — ОЖИДАНИЕ"

    text = (
        "🥇 <b>GOLD AI PRO 7.0 ELITE</b>\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"<b>{title}</b>\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"💰 Цена: <code>{data['price']:.2f}</code>\n"
        f"🎯 Сила модели: <b>{data['score']}/100</b>\n"
        f"⏱ Свежесть: {data['age']:.1f} мин.\n"
        f"📊 RSI: {data['rsi']:.1f}\n"
        f"📏 ATR: {data['atr']:.2f}\n"
        "\n"
    )

    if action != "WAIT":

        text += (
            f"🎯 Вход: <code>{data['entry']:.2f}</code>\n"
            f"🛑 Stop Loss: <code>{data['sl']:.2f}</code>\n"
            f"🥇 TP1: <code>{data['tp1']:.2f}</code>\n"
            f"🥈 TP2: <code>{data['tp2']:.2f}</code>\n"
            f"🥉 TP3: <code>{data['tp3']:.2f}</code>\n"
            "\n"
        )

    else:

        text += (
            "⛔ ВХОД НЕ ПОДТВЕРЖДЁН\n"
            "Не открывать сделку только по этому анализу.\n\n"
        )

    text += (
        "📡 <b>ТАЙМФРЕЙМЫ</b>\n"
    )

    for name, result in data["directions"].items():

        text += (
            f"{name}: {result['direction']} "
            f"({result['score']:+d})\n"
        )

    text += (
        "\n"
        "🧠 <b>SMART MONEY</b>\n"
        f"Структура: {data['structure']}\n"
        f"FVG: {data['fvg']}\n"
        f"Ликвидность: {data['liquidity']}\n"
        "\n"
        "🔎 <b>ПОДТВЕРЖДЕНИЯ</b>\n"
    )

    for reason in data["reasons"]:
        text += f"• {reason}\n"

    text += (
        "\n━━━━━━━━━━━━━━━━━━\n"
        "⚠️ Аналитический сигнал, не гарантия прибыли.\n"
        "Источник: Yahoo Finance\n"
        f"Инструмент: {SYMBOL}\n"
        "━━━━━━━━━━━━━━━━━━"
    )

    return text


# ============================================================
# СОХРАНЕНИЕ СИГНАЛОВ
# ============================================================

def save_signal(data):

    record = {
        "time": data["timestamp"],
        "action": data["action"],
        "price": data["price"],
        "score": data["score"],
        "sl": data["sl"],
        "tp1": data["tp1"],
        "tp2": data["tp2"],
        "tp3": data["tp3"],
    }

    state["signals"].append(record)

    state["signals"] = state["signals"][-500:]

    if data["action"] in ("BUY", "SELL"):

        trade = {
            "time": data["timestamp"],
            "action": data["action"],
            "entry": data["entry"],
            "sl": data["sl"],
            "tp1": data["tp1"],
            "tp2": data["tp2"],
            "tp3": data["tp3"],
            "status": "OPEN",
            "result": None,
        }

        state["trades"].append(trade)

    state["last_update"] = data["timestamp"]

    save_state()


# ============================================================
# ПРОВЕРКА ВИРТУАЛЬНЫХ СДЕЛОК
# ============================================================

def update_trades():

    open_trades = [
        trade for trade in state["trades"]
        if trade["status"] == "OPEN"
    ]

    if not open_trades:
        return []

    candles = fetch_yahoo("5m", "1d")

    closed = []

    for trade in open_trades:

        entry = trade["entry"]
        sl = trade["sl"]
        tp1 = trade["tp1"]
        tp2 = trade["tp2"]
        tp3 = trade["tp3"]

        direction = trade["action"]

        start = pd.to_datetime(
            trade["time"],
            utc=True,
        )

        candles_after = candles[
            candles.index > start
        ]

        for candle in candles_after.itertuples():

            if direction == "BUY":

                hit_sl = candle.Low <= sl
                hit_tp3 = candle.High >= tp3

            else:

                hit_sl = candle.High >= sl
                hit_tp3 = candle.Low <= tp3

            # Если одна свеча коснулась SL и TP3,
            # выбираем консервативный вариант — SL.

            if hit_sl:

                trade["status"] = "CLOSED"
                trade["result"] = "LOSS"
                trade["close_price"] = sl

                closed.append(trade)

                break

            if hit_tp3:

                trade["status"] = "CLOSED"
                trade["result"] = "WIN"
                trade["close_price"] = tp3

                closed.append(trade)

                break

            # Отмечаем промежуточные цели

            if direction == "BUY":

                if candle.High >= tp1:
                    trade["tp1_hit"] = True

                if candle.High >= tp2:
                    trade["tp2_hit"] = True

            else:

                if candle.Low <= tp1:
                    trade["tp1_hit"] = True

                if candle.Low <= tp2:
                    trade["tp2_hit"] = True

    if closed:
        save_state()

    return closed


# ============================================================
# СТАТИСТИКА
# ============================================================

def statistics_text():

    trades = state["trades"]

    closed = [
        t for t in trades
        if t["status"] == "CLOSED"
    ]

    wins = sum(
        1 for t in closed
        if t["result"] == "WIN"
    )

    losses = sum(
        1 for t in closed
        if t["result"] == "LOSS"
    )

    total = len(closed)

    winrate = (
        wins / total * 100
        if total else 0
    )

    open_count = sum(
        1 for t in trades
        if t["status"] == "OPEN"
    )

    return (
        "🥇 <b>GOLD AI PRO 7.0 ELITE</b>\n"
        "━━━━━━━━━━━━━━━━━━\n"
        "📊 <b>СТАТИСТИКА</b>\n\n"
        f"📈 Всего закрыто: {total}\n"
        f"🟢 Успешных: {wins}\n"
        f"🔴 Убыточных: {losses}\n"
        f"🎯 Успешность: {winrate:.1f}%\n"
        f"⏳ Открытых: {open_count}\n"
        f"📋 Всего сигналов: {len(trades)}\n"
        "\n"
        "⚠️ Это виртуальная статистика модели,\n"
        "а не подтверждённая прибыль брокерского счёта."
    )


# ============================================================
# АНАЛИЗ И ОТПРАВКА
# ============================================================

async def run_analysis(bot, auto=False):

    try:

        data = await asyncio.to_thread(
            analyze_market
        )

        message = format_signal(data)

        if not auto:

            await send_message(bot, message)

        if auto:

            key = (
                data["action"]
                + "_"
                + str(round(data["price"], 1))
                + "_"
                + str(data["score"])
            )

            previous = state.get("last_auto_signal", "")

            if (
                data["action"] in ("BUY", "SELL")
                and key != previous
            ):

                save_signal(data)

                state["last_auto_signal"] = key

                save_state()

                await send_message(bot, message)

        return data

    except Exception as error:

        log.exception("Ошибка анализа")

        if not auto:

            await send_message(
                bot,
                "⚠️ <b>Ошибка анализа</b>\n"
                f"<code>{str(error)[:500]}</code>",
            )

        return None


# ============================================================
# НОВОСТНОЙ / ВОЛАТИЛЬНЫЙ ИМПУЛЬС
# ============================================================

async def check_impulse(bot):

    try:

        df = await asyncio.to_thread(
            fetch_yahoo,
            "5m",
            "5d",
        )

        if len(df) < 30:
            return

        ranges = (
            df["High"] - df["Low"]
        )

        current_range = ranges.iloc[-1]

        average_range = ranges.iloc[-21:-1].mean()

        if average_range <= 0:
            return

        ratio = current_range / average_range

        if ratio < 2.0:
            return

        candle = df.iloc[-1]

        direction = (
            "ВОЗМОЖНЫЙ БЫЧИЙ ИМПУЛЬС"
            if candle["Close"] > candle["Open"]
            else "ВОЗМОЖНЫЙ МЕДВЕЖИЙ ИМПУЛЬС"
        )

        candle_time = df.index[-1].isoformat()

        if state.get("last_news_alert") == candle_time:
            return

        state["last_news_alert"] = candle_time

        save_state()

        await send_message(
            bot,
            "⚡ <b>GOLD AI PRO — MARKET IMPULSE</b>\n"
            "━━━━━━━━━━━━━━━━━━\n"
            f"📡 {direction}\n"
            f"📊 Размер свечи: {current_range:.2f}\n"
            f"📈 Средний диапазон: {average_range:.2f}\n"
            f"🔥 Волатильность: {ratio:.1f}x\n"
            "\n"
            "⚠️ Это обнаружение движения цены,\n"
            "а не подтверждённая новость."
        )

    except Exception:
        log.exception("Ошибка проверки импульса")


# ============================================================
# АВТОМАТИЧЕСКИЕ ЗАДАНИЯ
# ============================================================

async def auto_signal_job(context):

    log.info("Запуск автоматического анализа")

    await run_analysis(
        context.bot,
        auto=True,
    )


async def news_job(context):

    await check_impulse(
        context.bot
    )


async def tracker_job(context):

    try:

        closed = await asyncio.to_thread(
            update_trades
        )

        for trade in closed:

            result = (
                "🟢 TP3 — ЦЕЛЬ ДОСТИГНУТА"
                if trade["result"] == "WIN"
                else "🔴 STOP LOSS — СДЕЛКА ЗАКРЫТА"
            )

            await send_message(
                context.bot,
                "🥇 <b>TRADE TRACKER</b>\n"
                "━━━━━━━━━━━━━━━━━━\n"
                f"{result}\n"
                f"Направление: {trade['action']}\n"
                f"Вход: {trade['entry']:.2f}\n"
                f"Выход: {trade['close_price']:.2f}"
            )

    except Exception:
        log.exception("Ошибка Trade Tracker")


# ============================================================
# КОМАНДЫ TELEGRAM
# ============================================================

@owner_only
async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE):

    await update.message.reply_text(
        "🥇 GOLD AI PRO 7.0 ELITE\n"
        "━━━━━━━━━━━━━━━━━━\n"
        "Добро пожаловать!\n\n"
        "🎯 SNIPER — поиск входа\n"
        "📊 ПОЛНЫЙ АНАЛИЗ — все индикаторы\n"
        "📈 BUY / SELL — торговый сценарий\n"
        "📰 ИМПУЛЬС — волатильность\n"
        "📋 СТАТИСТИКА — результаты\n"
        "📂 ИСТОРИЯ — последние сигналы\n\n"
        "Выбери команду ниже.",
        reply_markup=keyboard(),
    )


@owner_only
async def signal_command(update: Update, context: ContextTypes.DEFAULT_TYPE):

    await update.message.reply_text(
        "🔍 Анализирую золото...\n"
        "Проверяю M5 / M15 / H1 / H4."
    )

    data = await run_analysis(
        context.bot,
        auto=False,
    )

    if data:
        save_signal(data)


@owner_only
async def stats_command(update: Update, context: ContextTypes.DEFAULT_TYPE):

    await update.message.reply_text(
        statistics_text(),
        parse_mode="HTML",
    )


@owner_only
async def history_command(update: Update, context: ContextTypes.DEFAULT_TYPE):

    signals = state["signals"][-10:]

    if not signals:

        await update.message.reply_text(
            "📂 История пока пустая."
        )

        return

    text = "📂 <b>ПОСЛЕДНИЕ СИГНАЛЫ</b>\n━━━━━━━━━━━━━━━━━━\n"

    for signal in reversed(signals):

        text += (
            f"\n{signal['action']} | "
            f"{signal['price']:.2f} | "
            f"{signal['score']}/100\n"
        )

    await update.message.reply_text(
        text,
        parse_mode="HTML",
    )


@owner_only
async def analysis_command(update: Update, context: ContextTypes.DEFAULT_TYPE):

    await update.message.reply_text(
        "📊 Запускаю полный анализ..."
    )

    data = await run_analysis(
        context.bot,
        auto=False,
    )

    if data:
        save_signal(data)


@owner_only
async def impulse_command(update: Update, context: ContextTypes.DEFAULT_TYPE):

    await update.message.reply_text(
        "⚡ Проверяю рыночный импульс..."
    )

    await check_impulse(context.bot)


@owner_only
async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE):

    await update.message.reply_text(
        "🥇 GOLD AI PRO 7.0 ELITE\n\n"
        "/start — главное меню\n"
        "/signal — SNIPER анализ\n"
        "/analysis — полный анализ\n"
        "/stats — статистика\n"
        "/history — история сигналов\n"
        "/impulse — рыночный импульс\n"
        "/help — помощь"
    )


# ============================================================
# ОБРАБОТКА КНОПОК
# ============================================================

@owner_only
async def text_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):

    text = update.message.text

    if text == "🎯 SNIPER":
        await signal_command(update, context)

    elif text == "📊 ПОЛНЫЙ АНАЛИЗ":
        await analysis_command(update, context)

    elif text == "📈 BUY / SELL":
        await signal_command(update, context)

    elif text == "📰 ИМПУЛЬС":
        await impulse_command(update, context)

    elif text == "📋 СТАТИСТИКА":
        await stats_command(update, context)

    elif text == "📂 ИСТОРИЯ":
        await history_command(update, context)

    elif text == "ℹ️ ПОМОЩЬ":
        await help_command(update, context)


# ============================================================
# ЗАПУСК
# ============================================================

async def post_init(application: Application):

    log.info("GOLD AI PRO 7.0 ELITE запущен")

    application.job_queue.run_repeating(
        auto_signal_job,
        interval=AUTO_INTERVAL,
        first=15,
        name="auto_signal",
    )

    application.job_queue.run_repeating(
        news_job,
        interval=NEWS_INTERVAL,
        first=45,
        name="news_impulse",
    )

    application.job_queue.run_repeating(
        tracker_job,
        interval=TRACK_INTERVAL,
        first=60,
        name="trade_tracker",
    )

    log.info("Scheduler started")


async def error_handler(update, context):

    log.exception(
        "Ошибка Telegram: %s",
        context.error,
    )


def main():

    if not BOT_TOKEN:

        raise RuntimeError(
            "BOT_TOKEN не установлен в Render Environment"
        )

    if OWNER_ID <= 0:

        raise RuntimeError(
            "Неверный OWNER_TELEGRAM_ID"
        )

    application = (
        Application.builder()
        .token(BOT_TOKEN)
        .post_init(post_init)
        .build()
    )

    application.add_handler(
        CommandHandler("start", start_command)
    )

    application.add_handler(
        CommandHandler("signal", signal_command)
    )

    application.add_handler(
        CommandHandler("analysis", analysis_command)
    )

    application.add_handler(
        CommandHandler("stats", stats_command)
    )

    application.add_handler(
        CommandHandler("history", history_command)
    )

    application.add_handler(
        CommandHandler("impulse", impulse_command)
    )

    application.add_handler(
        CommandHandler("help", help_command)
    )

    application.add_handler(
        MessageHandler(
            filters.TEXT & ~filters.COMMAND,
            text_handler,
        )
    )

    application.add_error_handler(
        error_handler
    )

    log.info(
        "GOLD AI PRO 7.0 ELITE | owner=%s | symbol=%s",
        OWNER_ID,
        SYMBOL,
    )

    application.run_polling(
        drop_pending_updates=True,
        allowed_updates=Update.ALL_TYPES,
    )


if __name__ == "__main__":
    main()
