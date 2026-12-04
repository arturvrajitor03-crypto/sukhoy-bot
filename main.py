
import os
import json
import time
import logging
import asyncio
from datetime import datetime, timezone, timedelta

import requests
import pandas as pd

from telegram import Update, ReplyKeyboardMarkup
from telegram.ext import (
    Application,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

# =====================================================
# GOLD AI PRO 5.1 PREMIUM
# =====================================================

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()

# ID владельца
OWNER_TELEGRAM_ID = 9238067002

SYMBOL = os.getenv("YAHOO_SYMBOL", "GC=F")

AUTO_SECONDS = 300
TRACK_SECONDS = 60
PIP_SIZE = 0.01
MIN_TOTAL_SCORE = 18

NEWS_URL = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"
STATE_FILE = "gold_ai_state.json"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s"
)

log = logging.getLogger("GOLD_AI_PRO")

session = requests.Session()
session.headers.update({
    "User-Agent": "Mozilla/5.0"
})

ACTIVE_TRADE = None
CLOSED_TRADES = []
AUTO_ENABLED = True

LAST_AUTO_KEY = None
LAST_IMPULSE_KEY = None
LAST_NEWS_ALERTS = set()

CACHE = {}
NEWS_CACHE = {"time": 0, "items": []}


# =====================================================
# ACCESS
# =====================================================

def is_owner(update):

    user = update.effective_user
    chat = update.effective_chat

    return bool(
        user
        and chat
        and chat.type == "private"
        and user.id == OWNER_TELEGRAM_ID
    )


async def owner_only(update, context):

    if is_owner(update):
        return True

    if update.effective_message:
        await update.effective_message.reply_text(
            "🔒 Доступ закрыт.\n"
            "Это личный бот владельца.\n\n"
            "Отправь /id для проверки ID."
        )

    return False


def keyboard():

    return ReplyKeyboardMarkup(
        [
            ["📡 СИГНАЛ", "📊 АНАЛИЗ"],
            ["🎯 МОЯ СДЕЛКА", "💰 СТАТИСТИКА"],
            ["📰 НОВОСТИ", "⚡ ИМПУЛЬС"],
            ["🟢 АВТО ВКЛ", "🔕 АВТО ВЫКЛ"],
            ["ℹ️ СТАТУС", "❓ ПОМОЩЬ"],
        ],
        resize_keyboard=True
    )


# =====================================================
# SAVE STATE
# =====================================================

def load_state():

    global ACTIVE_TRADE
    global CLOSED_TRADES
    global AUTO_ENABLED
    global LAST_AUTO_KEY
    global LAST_IMPULSE_KEY
    global LAST_NEWS_ALERTS

    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)

        ACTIVE_TRADE = data.get("active_trade")
        CLOSED_TRADES = data.get("closed_trades", [])
        AUTO_ENABLED = data.get("auto_enabled", True)

        LAST_AUTO_KEY = data.get("last_auto_key")
        LAST_IMPULSE_KEY = data.get("last_impulse_key")
        LAST_NEWS_ALERTS = set(data.get("last_news_alerts", []))

    except Exception:
        log.info("Создаётся новое состояние бота")


def save_state():

    data = {
        "active_trade": ACTIVE_TRADE,
        "closed_trades": CLOSED_TRADES[-3000:],
        "auto_enabled": AUTO_ENABLED,
        "last_auto_key": LAST_AUTO_KEY,
        "last_impulse_key": LAST_IMPULSE_KEY,
        "last_news_alerts": list(LAST_NEWS_ALERTS)[-300:]
    }

    temp = STATE_FILE + ".tmp"

    with open(temp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)

    os.replace(temp, STATE_FILE)


async def send_owner(context, message):

    try:
        await context.bot.send_message(
            chat_id=OWNER_TELEGRAM_ID,
            text=message
        )
    except Exception:
        log.exception("Ошибка отправки владельцу")


# =====================================================
# MARKET DATA
# =====================================================

def get_candles(interval="5m", period="5d"):

    key = (interval, period)
    now = time.time()

    cached = CACHE.get(key)

    if cached and now - cached["time"] < 45:
        return cached["df"].copy()

    url = (
        "https://query1.finance.yahoo.com/v8/finance/chart/"
        + SYMBOL
    )

    response = session.get(
        url,
        params={
            "interval": interval,
            "range": period
        },
        timeout=20
    )

    response.raise_for_status()

    data = response.json()["chart"]["result"][0]

    quote = data["indicators"]["quote"][0]

    df = pd.DataFrame({
        "time": pd.to_datetime(
            data["timestamp"],
            unit="s",
            utc=True
        ),
        "open": quote["open"],
        "high": quote["high"],
        "low": quote["low"],
        "close": quote["close"]
    })

    df = df.dropna().reset_index(drop=True)

    if len(df) > 1:
        df = df.iloc[:-1].copy()

    if len(df) < 55:
        raise ValueError("Недостаточно рыночных данных")

    CACHE[key] = {
        "time": now,
        "df": df.copy()
    }

    return df


def get_timeframe(tf):

    if tf == "M5":
        return get_candles("5m", "5d")

    if tf == "M15":
        return get_candles("15m", "5d")

    if tf == "H1":
        return get_candles("60m", "6mo")

    if tf == "H4":

        df = get_candles("60m", "6mo")

        df = (
            df.set_index("time")
            .resample("4h")
            .agg({
                "open": "first",
                "high": "max",
                "low": "min",
                "close": "last"
            })
            .dropna()
            .reset_index()
        )

        if len(df) > 1:
            df = df.iloc[:-1].copy()

        return df

    raise ValueError("Неизвестный таймфрейм")


# =====================================================
# INDICATORS
# =====================================================

def calculate_indicators(df):

    d = df.copy()

    close = d["close"]

    d["ema20"] = close.ewm(
        span=20,
        adjust=False
    ).mean()

    d["ema50"] = close.ewm(
        span=50,
        adjust=False
    ).mean()

    d["ema200"] = close.ewm(
        span=200,
        adjust=False
    ).mean()

    delta = close.diff()

    gain = delta.clip(lower=0).ewm(
        alpha=1/14,
        adjust=False
    ).mean()

    loss = (-delta.clip(upper=0)).ewm(
        alpha=1/14,
        adjust=False
    ).mean()

    rs = gain / loss.replace(0, 1e-10)

    d["rsi"] = 100 - 100 / (1 + rs)

    macd = (
        close.ewm(span=12, adjust=False).mean()
        -
        close.ewm(span=26, adjust=False).mean()
    )

    d["macd"] = macd

    d["macd_signal"] = macd.ewm(
        span=9,
        adjust=False
    ).mean()

    previous = close.shift(1)

    tr = pd.concat([
        d["high"] - d["low"],
        (d["high"] - previous).abs(),
        (d["low"] - previous).abs()
    ], axis=1).max(axis=1)

    d["atr"] = tr.ewm(
        alpha=1/14,
        adjust=False
    ).mean()

    return d


def analyze_timeframe(tf):

    df = calculate_indicators(
        get_timeframe(tf)
    )

    x = df.iloc[-1]

    score = 0
    reasons = []

    checks = [
        (
            x.ema20 > x.ema50,
            "EMA20 выше EMA50",
            "EMA20 ниже EMA50"
        ),
        (
            x.ema50 > x.ema200,
            "EMA50 выше EMA200",
            "EMA50 ниже EMA200"
        ),
        (
            x.close > x.ema20,
            "Цена выше EMA20",
            "Цена ниже EMA20"
        ),
        (
            x.macd > x.macd_signal,
            "MACD бычий",
            "MACD медвежий"
        )
    ]

    for condition, positive, negative in checks:

        score += 1 if condition else -1

        reasons.append(
            positive if condition else negative
        )

    if x.rsi >= 53:

        score += 1
        reasons.append(f"RSI {x.rsi:.1f} вверх")

    elif x.rsi <= 47:

        score -= 1
        reasons.append(f"RSI {x.rsi:.1f} вниз")

    else:

        reasons.append(f"RSI {x.rsi:.1f} нейтральный")

    previous = df.iloc[-21:-1]

    if x.close > previous["high"].max():

        score += 1
        reasons.append("Пробой максимума")

    elif x.close < previous["low"].min():

        score -= 1
        reasons.append("Пробой минимума")

    return {
        "score": score,
        "price": float(x.close),
        "atr": float(x.atr),
        "rsi": float(x.rsi),
        "time": x.time.isoformat(),
        "reasons": reasons
    }


# =====================================================
# MAIN ANALYSIS
# =====================================================

def analyze_market():

    frames = {
        tf: analyze_timeframe(tf)
        for tf in ("M5", "M15", "H1", "H4")
    }

    m5 = frames["M5"]
    m15 = frames["M15"]
    h1 = frames["H1"]
    h4 = frames["H4"]

    total = (
        m5["score"]
        + 2 * m15["score"]
        + 1.5 * h1["score"]
        + h4["score"]
    )

    buy = (
        total >= MIN_TOTAL_SCORE
        and m5["score"] >= 3
        and m15["score"] >= 4
        and h1["score"] >= 2
        and h4["score"] >= 1
        and m15["rsi"] < 75
    )

    sell = (
        total <= -MIN_TOTAL_SCORE
        and m5["score"] <= -3
        and m15["score"] <= -4
        and h1["score"] <= -2
        and h4["score"] <= -1
        and m15["rsi"] > 25
    )

    side = (
        "BUY" if buy
        else "SELL" if sell
        else "WAIT"
    )

    latest = max(
        datetime.fromisoformat(v["time"])
        for v in frames.values()
    )

    age = int(
        (datetime.now(timezone.utc) - latest).total_seconds()
        / 60
    )

    if age > 30:
        side = "WAIT"

    entry = m5["price"]
    atr = m5["atr"]

    sl = tp1 = tp2 = tp3 = None

    if side == "BUY":

        sl = entry - 1.5 * atr
        risk = entry - sl

        tp1 = entry + risk
        tp2 = entry + 1.8 * risk
        tp3 = entry + 2.5 * risk

    elif side == "SELL":

        sl = entry + 1.5 * atr
        risk = sl - entry

        tp1 = entry - risk
        tp2 = entry - 1.8 * risk
        tp3 = entry - 2.5 * risk

    return {
        "side": side,
        "frames": frames,
        "total": total,
        "entry": entry,
        "sl": sl,
        "tp1": tp1,
        "tp2": tp2,
        "tp3": tp3,
        "age": age,
        "key": f"{side}-{m15['time']}-{m5['time']}",
        "now": datetime.now(timezone.utc).strftime(
            "%d.%m.%Y %H:%M UTC"
        )
    }


# =====================================================
# SIGNAL MESSAGE
# =====================================================

def format_signal(x):

    title = {
        "BUY": "🟢 BUY — ПОКУПКА",
        "SELL": "🔴 SELL — ПРОДАЖА",
        "WAIT": "🟡 WAIT — ОЖИДАНИЕ"
    }[x["side"]]

    lines = [
        "🥇 GOLD AI PRO 5.1",
        "✦ PREMIUM SNIPER ✦",
        "━━━━━━━━━━━━━━━━━━",
        title,
        "━━━━━━━━━━━━━━━━━━",
        f"💰 Цена: {x['entry']:.2f}"
    ]

    if x["side"] in ("BUY", "SELL"):

        lines += [
            "",
            f"🛡 STOP LOSS: {x['sl']:.2f}",
            f"🎯 TAKE PROFIT 1: {x['tp1']:.2f}",
            f"🎯 TAKE PROFIT 2: {x['tp2']:.2f}",
            f"🏆 TAKE PROFIT 3: {x['tp3']:.2f}",
            "",
            f"📊 Сила сигнала: {x['total']:+.1f}",
            f"⏱ Свежесть: {x['age']} мин.",
            "🎯 Автоматическое сопровождение включено"
        ]

    else:

        lines += [
            "",
            "⏳ Подтверждения нет.",
            "🚫 Вход не рекомендуется.",
            f"📊 Сила рынка: {x['total']:+.1f}"
        ]

    lines += [
        "",
        "━━━━━━━━━━━━━━━━━━",
        f"🕒 {x['now']}",
        f"📈 Источник: {SYMBOL}",
        "⚠️ GC=F — фьючерсный ориентир,",
        "не точная котировка брокера XAUUSD."
    ]

    return "\n".join(lines)


# =====================================================
# TRADE TRACKING
# =====================================================

def create_trade(x):

    global ACTIVE_TRADE

    if ACTIVE_TRADE is not None:
        return False

    if x["side"] not in ("BUY", "SELL"):
        return False

    ACTIVE_TRADE = {
        "side": x["side"],
        "entry": x["entry"],
        "sl": x["sl"],
        "tp1": x["tp1"],
        "tp2": x["tp2"],
        "tp3": x["tp3"],
        "hit_tp1": False,
        "hit_tp2": False,
        "hit_tp3": False,
        "last_candle": None,
        "created_at": datetime.now(timezone.utc).isoformat()
    }

    save_state()

    return True


def trade_text():

    t = ACTIVE_TRADE

    if not t:
        return "📭 Активной сделки нет."

    return (
        "🥇 GOLD AI PRO — МОЯ СДЕЛКА\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"Направление: {t['side']}\n"
        f"💰 Вход: {t['entry']:.2f}\n"
        f"🛡 SL: {t['sl']:.2f}\n\n"
        f"🎯 TP1: {t['tp1']:.2f} "
        f"{'✅' if t['hit_tp1'] else '⏳'}\n"
        f"🎯 TP2: {t['tp2']:.2f} "
        f"{'✅' if t['hit_tp2'] else '⏳'}\n"
        f"🏆 TP3: {t['tp3']:.2f} "
        f"{'✅' if t['hit_tp3'] else '⏳'}"
    )


def calculate_pips(trade, price):

    direction = 1 if trade["side"] == "BUY" else -1

    return round(
        (price - trade["entry"]) * direction / PIP_SIZE,
        1
    )


def close_trade(price, reason):

    global ACTIVE_TRADE

    if not ACTIVE_TRADE:
        return None

    t = dict(ACTIVE_TRADE)

    result = {
        "side": t["side"],
        "entry": t["entry"],
        "exit": price,
        "pips": calculate_pips(t, price),
        "reason": reason,
        "closed_at": datetime.now(timezone.utc).isoformat(),
        "hit_tp1": t["hit_tp1"],
        "hit_tp2": t["hit_tp2"],
        "hit_tp3": t["hit_tp3"]
    }

    CLOSED_TRADES.append(result)

    ACTIVE_TRADE = None

    save_state()

    return result


def closed_text(r):

    icon = "🟢" if r["pips"] >= 0 else "🔴"

    return (
        "🥇 GOLD AI PRO — СДЕЛКА ЗАКРЫТА\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"{icon} {r['side']}\n"
        f"Вход: {r['entry']:.2f}\n"
        f"Выход: {r['exit']:.2f}\n"
        f"Результат: {r['pips']:+.1f} пипсов\n"
        f"Причина: {r['reason']}"
    )


async def trade_tracker(context):

    global ACTIVE_TRADE

    t = ACTIVE_TRADE

    if not t:
        return

    try:

        df = await asyncio.to_thread(
            get_candles,
            "5m",
            "5d"
        )

        candle = df.iloc[-1]

        candle_time = candle["time"].isoformat()

        if candle_time == t.get("last_candle"):
            return

        high = float(candle["high"])
        low = float(candle["low"])

        if t["side"] == "BUY":

            stop_hit = low <= t["sl"]
            hit1 = high >= t["tp1"]
            hit2 = high >= t["tp2"]
            hit3 = high >= t["tp3"]

        else:

            stop_hit = high >= t["sl"]
            hit1 = low <= t["tp1"]
            hit2 = low <= t["tp2"]
            hit3 = low <= t["tp3"]

        t["last_candle"] = candle_time

        # Если SL и TP задеты в одной свече,
        # считаем SL первым — консервативный расчёт.

        if stop_hit:

            record = close_trade(t["sl"], "STOP LOSS")

            if record:
                await send_owner(
                    context,
                    "🛑 STOP LOSS СРАБОТАЛ\n\n"
                    + closed_text(record)
                )

            return

        for flag, hit, target in [
            ("hit_tp1", hit1, "tp1"),
            ("hit_tp2", hit2, "tp2")
        ]:

            if hit and not t[flag]:

                t[flag] = True

                save_state()

                await send_owner(
                    context,
                    f"🥇 GOLD AI PRO — {target.upper()} ДОСТИГНУТ ✅\n"
                    f"Цена: {t[target]:.2f}\n\n"
                    + trade_text()
                )

        if hit3 and not t["hit_tp3"]:

            t["hit_tp3"] = True

            record = close_trade(t["tp3"], "TAKE PROFIT 3")

            if record:
                await send_owner(
                    context,
                    "🏆 TAKE PROFIT 3 ДОСТИГНУТ!\n\n"
                    + closed_text(record)
                )

            return

        save_state()

    except Exception:
        log.exception("Ошибка TP/SL tracker")


# =====================================================
# STATISTICS
# =====================================================

def get_stats(days=None, month=False):

    now = datetime.now(timezone.utc)

    selected = []

    for trade in CLOSED_TRADES:

        try:
            date = datetime.fromisoformat(trade["closed_at"])
        except Exception:
            continue

        if month:

            if date.year == now.year and date.month == now.month:
                selected.append(trade)

        elif days:

            if now - date <= timedelta(days=days):
                selected.append(trade)

        else:

            selected.append(trade)

    total = len(selected)

    wins = sum(1 for t in selected if t["pips"] > 0)

    losses = sum(1 for t in selected if t["pips"] < 0)

    pips = sum(t["pips"] for t in selected)

    return {
        "total": total,
        "wins": wins,
        "losses": losses,
        "pips": round(pips, 1),
        "winrate": round(wins / total * 100, 1) if total else 0
    }


def statistics_text():

    periods = [
        ("📅 СЕГОДНЯ", get_stats(days=1)),
        ("📆 7 ДНЕЙ", get_stats(days=7)),
        ("🗓 МЕСЯЦ", get_stats(month=True)),
        ("🏆 ВСЁ ВРЕМЯ", get_stats())
    ]

    lines = [
        "🥇 GOLD AI PRO",
        "✦ PREMIUM STATISTICS ✦",
        "━━━━━━━━━━━━━━━━━━"
    ]

    for name, s in periods:

        lines += [
            "",
            name,
            f"Сделок: {s['total']}",
            f"🟢 Плюс: {s['wins']}",
            f"🔴 Минус: {s['losses']}",
            f"📊 Пипсы: {s['pips']:+.1f}",
            f"🎯 Успешность: {s['winrate']}%"
        ]

    lines += [
        "",
        "━━━━━━━━━━━━━━━━━━",
        "📌 Виртуальная статистика по движению цены."
    ]

    return "\n".join(lines)


# =====================================================
# NEWS
# =====================================================

def get_news():

    if NEWS_CACHE["items"] and time.time() - NEWS_CACHE["time"] < 300:
        return NEWS_CACHE["items"]

    response = session.get(NEWS_URL, timeout=20)

    response.raise_for_status()

    raw = response.json()

    items = []

    for item in raw if isinstance(raw, list) else []:

        if str(item.get("country", "")).upper() != "USD":
            continue

        if str(item.get("impact", "")).lower() != "high":
            continue

        try:

            dt = datetime.fromisoformat(
                str(item.get("date", "")).replace("Z", "+00:00")
            )

            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)

        except Exception:
            continue

        items.append({
            "time": dt.astimezone(timezone.utc),
            "title": item.get("title", "Новость США"),
            "forecast": item.get("forecast", "—"),
            "previous": item.get("previous", "—")
        })

    NEWS_CACHE["time"] = time.time()
    NEWS_CACHE["items"] = items

    return items


def news_text():

    items = get_news()

    now = datetime.now(timezone.utc)

    upcoming = [
        x for x in items
        if -15 <= (x["time"] - now).total_seconds() / 60 <= 1440
    ]

    if not upcoming:

        return (
            "🥇 GOLD AI PRO — PREMIUM NEWS\n"
            "━━━━━━━━━━━━━━━━━━\n"
            "Важных новостей USD на ближайшие 24 часа не найдено."
        )

    lines = [
        "🥇 GOLD AI PRO — PREMIUM NEWS",
        "━━━━━━━━━━━━━━━━━━"
    ]

    for x in sorted(upcoming, key=lambda a: a["time"])[:12]:

        minutes = int(
            (x["time"] - now).total_seconds() / 60
        )

        when = (
            "УЖЕ ВЫШЛА" if minutes < 0
            else f"через {minutes} мин."
        )

        lines += [
            "",
            f"🇺🇸 {x['title']}",
            f"⏰ {x['time'].strftime('%d.%m %H:%M UTC')}",
            f"Статус: {when}",
            f"Прогноз: {x['forecast']}",
            f"Предыдущее: {x['previous']}"
        ]

    lines += [
        "",
        "⚠️ Новость — не торговый сигнал."
    ]

    return "\n".join(lines)


# =====================================================
# BIG IMPULSE
# =====================================================

def detect_impulse():

    df = get_candles("5m", "5d")

    d = df.iloc[:-1].copy()

    close = d["close"]

    previous = close.shift(1)

    tr = pd.concat([
        d["high"] - d["low"],
        (d["high"] - previous).abs(),
        (d["low"] - previous).abs()
    ], axis=1).max(axis=1)

    atr = float(
        tr.ewm(alpha=1/14, adjust=False).mean().iloc[-1]
    )

    x = df.iloc[-1]

    body = abs(float(x["close"]) - float(x["open"]))

    candle_range = float(x["high"]) - float(x["low"])

    if atr <= 0 or candle_range <= 0:
        return None

    if candle_range < 1.6 * atr:
        return None

    if body < atr:
        return None

    if body / candle_range < 0.65:
        return None

    return {
        "direction": (
            "ВВЕРХ 🟢" if x["close"] > x["open"]
            else "ВНИЗ 🔴"
        ),
        "open": float(x["open"]),
        "close": float(x["close"]),
        "range_atr": candle_range / atr,
        "body_atr": body / atr,
        "key": x["time"].isoformat()
    }


def impulse_text(x):

    if not x:
        return "⚡ Сильный импульс сейчас не обнаружен."

    return (
        "🥇 GOLD AI PRO — BIG IMPULSE\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"Направление: {x['direction']}\n"
        f"Цена: {x['open']:.2f} → {x['close']:.2f}\n"
        f"Диапазон: {x['range_atr']:.1f} ATR\n"
        f"Тело свечи: {x['body_atr']:.1f} ATR\n\n"
        "⚠️ Это предупреждение, а не сигнал BUY/SELL."
    )


# =====================================================
# COMMANDS
# =====================================================

async def cmd_id(update, context):

    user = update.effective_user

    if user:

        await update.effective_message.reply_text(
            f"Твой Telegram ID: {user.id}\n"
            f"ID владельца: {OWNER_TELEGRAM_ID}\n"
            f"Доступ: {'РАЗРЕШЁН' if user.id == OWNER_TELEGRAM_ID else 'ЗАПРЕЩЁН'}"
        )


async def cmd_start(update, context):

    if not await owner_only(update, context):
        return

    await update.effective_message.reply_text(
        "🥇 GOLD AI PRO 5.1 PREMIUM\n"
        "━━━━━━━━━━━━━━━━━━\n"
        "🟢 Доступ владельца подтверждён.\n"
        "📡 Автоматический анализ активен.\n"
        "🎯 TP/SL tracker активен.\n"
        "📰 Новости USD активны.\n"
        "⚡ BIG IMPULSE активен.\n\n"
        "Выбирай действие в меню.",
        reply_markup=keyboard()
    )


async def cmd_signal(update, context):

    if not await owner_only(update, context):
        return

    msg = await update.effective_message.reply_text(
        "⏳ GOLD AI PRO анализирует рынок..."
    )

    try:

        result = await asyncio.to_thread(analyze_market)

        answer = format_signal(result)

        if result["side"] in ("BUY", "SELL"):

            if create_trade(result):

                answer += "\n\n✅ Сделка добавлена в сопровождение."

            else:

                answer += "\n\n⚠️ Уже есть активная сделка."

        await msg.edit_text(answer)

    except Exception as e:

        log.exception("Ошибка анализа")

        await msg.edit_text(
            f"⚠️ Ошибка анализа:\n{str(e)[:400]}"
        )


async def cmd_news(update, context):

    if not await owner_only(update, context):
        return

    try:

        answer = await asyncio.to_thread(news_text)

        await update.effective_message.reply_text(answer)

    except Exception as e:

        await update.effective_message.reply_text(
            f"⚠️ Новости временно недоступны:\n{str(e)[:300]}"
        )


async def cmd_impulse(update, context):

    if not await owner_only(update, context):
        return

    try:

        result = await asyncio.to_thread(detect_impulse)

        await update.effective_message.reply_text(
            impulse_text(result)
        )

    except Exception as e:

        await update.effective_message.reply_text(
            f"⚠️ Ошибка импульса: {str(e)[:300]}"
        )


async def cmd_trade(update, context):

    if not await owner_only(update, context):
        return

    await update.effective_message.reply_text(
        trade_text()
    )


async def cmd_stats(update, context):

    if not await owner_only(update, context):
        return

    await update.effective_message.reply_text(
        statistics_text()
    )


async def cmd_history(update, context):

    if not await owner_only(update, context):
        return

    if not CLOSED_TRADES:

        await update.effective_message.reply_text(
            "📭 История закрытых сделок пока пустая."
        )

        return

    lines = [
        "🥇 GOLD AI PRO — ИСТОРИЯ",
        "━━━━━━━━━━━━━━━━━━"
    ]

    for t in reversed(CLOSED_TRADES[-10:]):

        icon = "🟢" if t["pips"] >= 0 else "🔴"

        lines += [
            "",
            f"{icon} {t['side']} {t['pips']:+.1f} пипсов",
            f"Вход: {t['entry']:.2f}",
            f"Выход: {t['exit']:.2f}",
            f"Причина: {t['reason']}"
        ]

    await update.effective_message.reply_text(
        "\n".join(lines)
    )


async def cmd_status(update, context):

    if not await owner_only(update, context):
        return

    await update.effective_message.reply_text(
        "🥇 GOLD AI PRO 5.1\n"
        "✦ SYSTEM STATUS ✦\n"
        "━━━━━━━━━━━━━━━━━━\n"
        "🟢 Бот запущен\n"
        f"📈 Инструмент: {SYMBOL}\n"
        "⏱ Таймфреймы: M5 / M15 / H1 / H4\n"
        "📊 EMA / RSI / MACD / ATR\n"
        f"Авто: {'ВКЛЮЧЕН' if AUTO_ENABLED else 'ВЫКЛЮЧЕН'}\n"
        f"Активная сделка: {'ДА' if ACTIVE_TRADE else 'НЕТ'}\n"
        f"Закрытые сделки: {len(CLOSED_TRADES)}\n"
        f"ID владельца: {OWNER_TELEGRAM_ID}"
    )


async def cmd_auto_on(update, context):

    global AUTO_ENABLED

    if not await owner_only(update, context):
        return

    AUTO_ENABLED = True
    save_state()

    await update.effective_message.reply_text(
        "🟢 АВТОМАТИКА ВКЛЮЧЕНА"
    )


async def cmd_auto_off(update, context):

    global AUTO_ENABLED

    if not await owner_only(update, context):
        return

    AUTO_ENABLED = False
    save_state()

    await update.effective_message.reply_text(
        "🔕 Автоматические сигналы, новости и импульсы выключены.\n"
        "Сопровождение открытой сделки продолжает работать."
    )


async def cmd_help(update, context):

    if not await owner_only(update, context):
        return

    await update.effective_message.reply_text(
        "🥇 GOLD AI PRO 5.1 — HELP\n"
        "━━━━━━━━━━━━━━━━━━\n"
        "/start — меню\n"
        "/id — Telegram ID\n"
        "/signal — сигнал\n"
        "/news — новости USD\n"
        "/impulse — большой импульс\n"
        "/trade — активная сделка\n"
        "/stats — статистика\n"
        "/history — история\n"
        "/status — состояние бота\n"
        "/auto_on — включить автоматику\n"
        "/auto_off — выключить автоматику\n\n"
        "⚠️ Бот не открывает реальные ордера у брокера."
    )


# =====================================================
# MENU
# =====================================================

async def menu_router(update, context):

    if not await owner_only(update, context):
        return

    text = (update.effective_message.text or "").strip()

    routes = {
        "📡 СИГНАЛ": cmd_signal,
        "📊 АНАЛИЗ": cmd_signal,
        "🎯 МОЯ СДЕЛКА": cmd_trade,
        "💰 СТАТИСТИКА": cmd_stats,
        "📰 НОВОСТИ": cmd_news,
        "⚡ ИМПУЛЬС": cmd_impulse,
        "🟢 АВТО ВКЛ": cmd_auto_on,
        "🔕 АВТО ВЫКЛ": cmd_auto_off,
        "ℹ️ СТАТУС": cmd_status,
        "❓ ПОМОЩЬ": cmd_help
    }

    handler = routes.get(text)

    if handler:
        await handler(update, context)


# =====================================================
# AUTOMATIC SIGNALS
# =====================================================

async def auto_signal_job(context):

    global LAST_AUTO_KEY

    if not AUTO_ENABLED:
        return

    if ACTIVE_TRADE is not None:
        return

    try:

        result = await asyncio.to_thread(analyze_market)

        if result["side"] not in ("BUY", "SELL"):
            return

        if result["key"] == LAST_AUTO_KEY:
            return

        if create_trade(result):

            LAST_AUTO_KEY = result["key"]

            save_state()

            await send_owner(
                context,
                format_signal(result)
                + "\n\n✅ Сделка добавлена в сопровождение."
            )

    except Exception:
        log.exception("Ошибка автоматического сигнала")


# =====================================================
# NEWS AND IMPULSE ALERTS
# =====================================================

async def news_impulse_job(context):

    global LAST_IMPULSE_KEY

    if not AUTO_ENABLED:
        return

    try:

        items = await asyncio.to_thread(get_news)

        now = datetime.now(timezone.utc)

        for item in items:

            minutes = (
                item["time"] - now
            ).total_seconds() / 60

            if not -5 <= minutes <= 30:
                continue

            key = (
                item["title"]
                + "|"
                + item["time"].isoformat()
            )

            if key in LAST_NEWS_ALERTS:
                continue

            LAST_NEWS_ALERTS.add(key)

            await send_owner(
                context,
                "🥇 GOLD AI PRO — PREMIUM NEWS\n"
                "━━━━━━━━━━━━━━━━━━\n"
                f"🇺🇸 {item['title']}\n"
                f"⏰ {item['time'].strftime('%H:%M UTC')}\n"
                f"Прогноз: {item['forecast']}\n"
                f"Предыдущее: {item['previous']}\n\n"
                "⚠️ Возможна высокая волатильность."
            )

        save_state()

    except Exception:
        log.exception("Ошибка новостей")

    try:

        impulse = await asyncio.to_thread(detect_impulse)

        if impulse and impulse["key"] != LAST_IMPULSE_KEY:

            LAST_IMPULSE_KEY = impulse["key"]

            save_state()

            await send_owner(
                context,
                impulse_text(impulse)
            )

    except Exception:
        log.exception("Ошибка импульса")


# =====================================================
# STARTUP
# =====================================================

async def post_init(application):

    application.job_queue.run_repeating(
        auto_signal_job,
        interval=AUTO_SECONDS,
        first=45,
        name="gold_auto_signal"
    )

    application.job_queue.run_repeating(
        news_impulse_job,
        interval=300,
        first=90,
        name="gold_news_impulse"
    )

    application.job_queue.run_repeating(
        trade_tracker,
        interval=TRACK_SECONDS,
        first=120,
        name="gold_trade_tracker"
    )

    log.info("GOLD AI PRO 5.1 PREMIUM запущен")
    log.info("OWNER ID: %s", OWNER_TELEGRAM_ID)


def main():

    if not BOT_TOKEN:
        raise RuntimeError(
            "BOT_TOKEN отсутствует в Render Environment"
        )

    load_state()

    application = (
        Application.builder()
        .token(BOT_TOKEN)
        .post_init(post_init)
        .build()
    )

    application.add_handler(
        CommandHandler("id", cmd_id)
    )

    application.add_handler(
        CommandHandler("start", cmd_start)
    )

    application.add_handler(
        CommandHandler("signal", cmd_signal)
    )

    application.add_handler(
        CommandHandler("news", cmd_news)
    )

    application.add_handler(
        CommandHandler("impulse", cmd_impulse)
    )

    application.add_handler(
        CommandHandler("trade", cmd_trade)
    )

    application.add_handler(
        CommandHandler("stats", cmd_stats)
    )

    application.add_handler(
        CommandHandler("history", cmd_history)
    )

    application.add_handler(
        CommandHandler("status", cmd_status)
    )

    application.add_handler(
        CommandHandler("auto_on", cmd_auto_on)
    )

    application.add_handler(
        CommandHandler("auto_off", cmd_auto_off)
    )

    application.add_handler(
        CommandHandler("help", cmd_help)
    )

    application.add_handler(
        MessageHandler(
            filters.TEXT & ~filters.COMMAND,
            menu_router
        )
    )

    log.info("Запуск GOLD AI PRO 5.1...")

    application.run_polling(
        drop_pending_updates=True,
        allowed_updates=Update.ALL_TYPES
    )


if __name__ == "__main__":
    main()
