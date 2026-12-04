
import os
import json
import time
import logging
import asyncio
from datetime import datetime, timezone

import requests
import pandas as pd
from telegram import Update
from telegram.ext import Application, CommandHandler, ContextTypes

# =====================================================
# GOLD AI PRO 4.0
# BUY / SELL + NEWS + BIG IMPULSE
# Автоматическое отслеживание TP1 / TP2 / TP3 / SL
# =====================================================

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
SYMBOL = os.getenv("YAHOO_SYMBOL", "GC=F").strip() or "GC=F"

AUTO_SECONDS = 900
NEWS_SECONDS = 300
TRACK_SECONDS = 60

MAX_TRACK_CANDLE_AGE = 15

NEWS_URL = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"

SUBSCRIBERS_FILE = "subscribers.json"
STATE_FILE = "gold_ai_state.json"

CANDLE_CACHE = {}
NEWS_CACHE = {"at": 0, "items": []}

LAST_AUTO_KEY = None
LAST_IMPULSE_KEY = None
LAST_NEWS_ALERTS = set()

ACTIVE_TRADE = None

MIN_TOTAL_SCORE = 14

# ---------------- ЛОГИ ----------------

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s"
)

logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("telegram").setLevel(logging.WARNING)
logging.getLogger("telegram.ext").setLevel(logging.WARNING)

log = logging.getLogger("GOLD_AI_PRO")

http = requests.Session()
http.headers.update({"User-Agent": "Mozilla/5.0"})


class DataError(Exception):
    pass


# ---------------- СОХРАНЕНИЕ ----------------

def read_json(path, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def write_json(path, data):
    temp = path + ".tmp"

    with open(temp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)

    os.replace(temp, path)


def subscribers():
    data = read_json(SUBSCRIBERS_FILE, [])
    result = set()

    for item in data:
        try:
            result.add(int(item))
        except (ValueError, TypeError):
            pass

    return result


def save_subscribers(items):
    write_json(SUBSCRIBERS_FILE, sorted(items))


def load_state():
    global LAST_AUTO_KEY
    global LAST_IMPULSE_KEY
    global LAST_NEWS_ALERTS
    global ACTIVE_TRADE

    state = read_json(STATE_FILE, {})

    LAST_AUTO_KEY = state.get("last_auto_key")
    LAST_IMPULSE_KEY = state.get("last_impulse_key")

    LAST_NEWS_ALERTS = set(
        state.get("last_news_alerts", [])
    )

    ACTIVE_TRADE = state.get("active_trade")


def save_state():
    write_json(STATE_FILE, {
        "last_auto_key": LAST_AUTO_KEY,
        "last_impulse_key": LAST_IMPULSE_KEY,
        "last_news_alerts": list(LAST_NEWS_ALERTS)[-300:],
        "active_trade": ACTIVE_TRADE
    })


# ---------------- ОТПРАВКА СООБЩЕНИЙ ----------------

async def send_to_subscribers(context, message):

    for chat_id in subscribers():

        try:
            await context.bot.send_message(
                chat_id=chat_id,
                text=message
            )

        except Exception:
            log.exception(
                "Ошибка отправки сообщения пользователю"
            )


# ---------------- СВЕЧИ ----------------

def candles(interval, period, cache_seconds=45):

    key = (interval, period)
    now = time.time()

    old = CANDLE_CACHE.get(key)

    if old and now - old["at"] < cache_seconds:
        return old["df"].copy()

    url = (
        "https://query1.finance.yahoo.com/"
        f"v8/finance/chart/{SYMBOL}"
    )

    try:

        response = http.get(
            url,
            params={
                "interval": interval,
                "range": period
            },
            timeout=20
        )

        response.raise_for_status()

        payload = response.json().get("chart", {})

        if payload.get("error"):
            raise DataError(str(payload["error"]))

        results = payload.get("result") or []

        if not results:
            raise DataError("Yahoo Finance не вернул свечи")

        result = results[0]
        quote = result["indicators"]["quote"][0]

        df = pd.DataFrame({
            "time": pd.to_datetime(
                result["timestamp"],
                unit="s",
                utc=True
            ),
            "open": quote["open"],
            "high": quote["high"],
            "low": quote["low"],
            "close": quote["close"]
        }).dropna()

        df = df.sort_values("time").reset_index(drop=True)

        # Не используем незакрытую свечу
        if len(df) > 1:
            df = df.iloc[:-1].copy()

        if len(df) < 55:
            raise DataError(
                f"Недостаточно свечей: {len(df)}"
            )

        CANDLE_CACHE[key] = {
            "at": now,
            "df": df.copy()
        }

        return df

    except Exception as exc:

        if old and now - old["at"] < 1800:
            log.warning("Используется кэш свечей")
            return old["df"].copy()

        raise DataError(
            f"Ошибка Yahoo Finance: {exc}"
        )


def timeframe(tf):

    if tf == "M5":
        return candles("5m", "5d")

    if tf == "M15":
        return candles("15m", "5d")

    if tf == "H1":
        return candles("60m", "6mo", 120)

    if tf == "H4":

        hourly = candles("60m", "6mo", 120)

        df = (
            hourly.set_index("time")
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

        if len(df) < 55:
            raise DataError("Недостаточно свечей H4")

        return df

    raise ValueError("Неизвестный таймфрейм")


# ---------------- ИНДИКАТОРЫ ----------------

def evaluate(raw):

    d = raw.copy()
    close = d["close"]

    d["ema20"] = close.ewm(
        span=20, adjust=False
    ).mean()

    d["ema50"] = close.ewm(
        span=50, adjust=False
    ).mean()

    d["ema200"] = close.ewm(
        span=200, adjust=False
    ).mean()

    delta = close.diff()

    gain = delta.clip(lower=0).ewm(
        alpha=1/14, adjust=False
    ).mean()

    loss = (-delta.clip(upper=0)).ewm(
        alpha=1/14, adjust=False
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
        span=9, adjust=False
    ).mean()

    previous = close.shift(1)

    tr = pd.concat([
        d["high"] - d["low"],
        (d["high"] - previous).abs(),
        (d["low"] - previous).abs()
    ], axis=1).max(axis=1)

    d["atr"] = tr.ewm(
        alpha=1/14, adjust=False
    ).mean()

    x = d.iloc[-1]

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
        reasons.append(f"RSI {x.rsi:.1f}: вверх")

    elif x.rsi <= 47:

        score -= 1
        reasons.append(f"RSI {x.rsi:.1f}: вниз")

    else:

        reasons.append(
            f"RSI {x.rsi:.1f}: нейтральный"
        )

    previous20 = d.iloc[-21:-1]

    if x.close > previous20["high"].max():

        score += 1
        reasons.append("Пробой максимума 20 свечей")

    elif x.close < previous20["low"].min():

        score -= 1
        reasons.append("Пробой минимума 20 свечей")

    else:

        reasons.append("Цена внутри диапазона")

    return {
        "score": int(score),
        "price": float(x.close),
        "atr": float(d["atr"].iloc[-1]),
        "rsi": float(x.rsi),
        "time": x.time.isoformat(),
        "reasons": reasons
    }


# ---------------- АНАЛИЗ РЫНКА ----------------

def analyze_market():

    frames = {
        tf: evaluate(timeframe(tf))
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

    side = "WAIT"

    if (
        total >= MIN_TOTAL_SCORE
        and m5["score"] >= 2
        and m15["score"] >= 3
        and h1["score"] >= 0
        and h4["score"] >= -1
    ):

        side = "BUY"

    elif (
        total <= -MIN_TOTAL_SCORE
        and m5["score"] <= -2
        and m15["score"] <= -3
        and h1["score"] <= 0
        and h4["score"] <= 1
    ):

        side = "SELL"

    latest = max(
        datetime.fromisoformat(v["time"])
        for v in frames.values()
    )

    age = max(
        0,
        int(
            (
                datetime.now(timezone.utc) - latest
            ).total_seconds() / 60
        )
    )

    if age > 180:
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
        "now": datetime.now(
            timezone.utc
        ).strftime("%Y-%m-%d %H:%M UTC")
    }


# ---------------- ТОРГОВЫЙ СИГНАЛ ----------------

def format_signal(x):

    if x["side"] == "BUY":
        title = "🟢 BUY — ПОКУПКА"

    elif x["side"] == "SELL":
        title = "🔴 SELL — ПРОДАЖА"

    else:
        title = "🟡 WAIT — ОЖИДАНИЕ"

    lines = [
        "🥇 GOLD AI PRO 4.0",
        title,
        "━━━━━━━━━━━━━━━━━━",
        f"💰 Вход: {x['entry']:.2f}"
    ]

    if x["side"] in ("BUY", "SELL"):

        lines += [
            "",
            f"🛑 STOP LOSS: {x['sl']:.2f}",
            f"🎯 TP1: {x['tp1']:.2f}",
            f"🎯 TP2: {x['tp2']:.2f}",
            f"🏆 TP3: {x['tp3']:.2f}",
            "",
            f"📊 Сила сигнала: {x['total']:+.1f}",
            f"⏱ Свежесть свечи: {x['age']} мин.",
            "",
            "⏳ Ожидание результата сделки."
        ]

    else:

        lines += [
            "",
            "⏳ Подтверждения нет.",
            "❌ Не входить — ждать."
        ]

    lines += [
        "",
        "⚠️ GC=F — фьючерсный ориентир.",
        "Сверяй котировку XAUUSD в MT5."
    ]

    return "\n".join(lines)


# ---------------- СОЗДАНИЕ АКТИВНОЙ СДЕЛКИ ----------------

def create_active_trade(result):

    global ACTIVE_TRADE

    if result["side"] not in ("BUY", "SELL"):
        return False

    if ACTIVE_TRADE is not None:
        return False

    ACTIVE_TRADE = {
        "side": result["side"],
        "entry": result["entry"],
        "sl": result["sl"],
        "tp1": result["tp1"],
        "tp2": result["tp2"],
        "tp3": result["tp3"],

        "hit_tp1": False,
        "hit_tp2": False,
        "hit_tp3": False,
        "hit_sl": False,

        "last_checked_candle": None,
        "created_at": datetime.now(
            timezone.utc
        ).isoformat(),

        "signal_key": result["key"]
    }

    save_state()

    return True


# ---------------- ПРОГРЕСС СДЕЛКИ ----------------

def trade_progress(trade):

    tp1 = "✅" if trade["hit_tp1"] else "⏳"
    tp2 = "✅" if trade["hit_tp2"] else "⏳"
    tp3 = "✅" if trade["hit_tp3"] else "⏳"

    sl = "❌ СРАБОТАЛ" if trade["hit_sl"] else "🛡️ АКТИВЕН"

    return (
        "🥇 GOLD AI PRO — СОПРОВОЖДЕНИЕ\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"Направление: {trade['side']}\n"
        f"💰 Вход: {trade['entry']:.2f}\n\n"
        f"🛑 SL: {trade['sl']:.2f} — {sl}\n\n"
        f"🎯 TP1: {trade['tp1']:.2f} — {tp1}\n"
        f"🎯 TP2: {trade['tp2']:.2f} — {tp2}\n"
        f"🏆 TP3: {trade['tp3']:.2f} — {tp3}"
    )


# ---------------- ПРОВЕРКА TP И SL ----------------

async def trade_tracker_job(context: ContextTypes.DEFAULT_TYPE):

    global ACTIVE_TRADE

    trade = ACTIVE_TRADE

    if not trade:
        return

    try:

        df = await asyncio.to_thread(
            candles,
            "5m",
            "5d",
            20
        )

        if df.empty:
            return

        candle = df.iloc[-1]

        candle_time = candle["time"].isoformat()

        # Не проверяем одну свечу повторно
        if candle_time == trade.get("last_checked_candle"):
            return

        candle_age = (
            datetime.now(timezone.utc)
            - candle["time"].to_pydatetime()
        ).total_seconds() / 60

        if candle_age > MAX_TRACK_CANDLE_AGE:
            log.warning(
                "Старая свеча — отслеживание временно пропущено"
            )
            return

        high = float(candle["high"])
        low = float(candle["low"])

        side = trade["side"]

        if side == "BUY":

            stop_hit = low <= trade["sl"]

            tp1_hit = high >= trade["tp1"]
            tp2_hit = high >= trade["tp2"]
            tp3_hit = high >= trade["tp3"]

        else:

            stop_hit = high >= trade["sl"]

            tp1_hit = low <= trade["tp1"]
            tp2_hit = low <= trade["tp2"]
            tp3_hit = low <= trade["tp3"]

        trade["last_checked_candle"] = candle_time

        # Если в одной свече задеты SL и TP,
        # выбираем консервативный вариант — SL первым.
        if stop_hit:

            trade["hit_sl"] = True

            save_state()

            message = (
                "🛑 STOP LOSS — GOLD AI PRO\n"
                "━━━━━━━━━━━━━━━━━━\n"
                "🔴 STOP LOSS ДОСТИГНУТ\n\n"
                f"Направление: {side}\n"
                f"💰 Вход: {trade['entry']:.2f}\n"
                f"🛑 SL: {trade['sl']:.2f}\n\n"
                f"{trade_progress(trade)}\n\n"
                "❌ Сделка завершена по стопу."
            )

            await send_to_subscribers(
                context,
                message
            )

            ACTIVE_TRADE = None
            save_state()

            return

        # TP1
        if tp1_hit and not trade["hit_tp1"]:

            trade["hit_tp1"] = True
            save_state()

            await send_to_subscribers(
                context,
                "🎯 TP1 ДОСТИГНУТ! ✅\n"
                "━━━━━━━━━━━━━━━━━━\n"
                f"💰 Цена цели: {trade['tp1']:.2f}\n\n"
                f"{trade_progress(trade)}"
            )

        # TP2
        if tp2_hit and not trade["hit_tp2"]:

            trade["hit_tp2"] = True
            save_state()

            await send_to_subscribers(
                context,
                "🎯 TP2 ДОСТИГНУТ! ✅\n"
                "━━━━━━━━━━━━━━━━━━\n"
                f"💰 Цена цели: {trade['tp2']:.2f}\n\n"
                f"{trade_progress(trade)}"
            )

        # TP3
        if tp3_hit and not trade["hit_tp3"]:

            trade["hit_tp3"] = True
            save_state()

            await send_to_subscribers(
                context,
                "🏆 TP3 ДОСТИГНУТ! ✅\n"
                "━━━━━━━━━━━━━━━━━━\n"
                f"💰 Цена цели: {trade['tp3']:.2f}\n\n"
                f"{trade_progress(trade)}\n\n"
                "🥇 ВСЕ ТРИ ЦЕЛИ ДОСТИГНУТЫ!\n"
                "✅ Сделка завершена."
            )

            ACTIVE_TRADE = None
            save_state()

            return

        save_state()

    except Exception:

        log.exception(
            "Ошибка отслеживания TP/SL"
        )


# ---------------- НОВОСТИ ----------------

def economic_news():

    now = time.time()

    if (
        NEWS_CACHE["items"]
        and now - NEWS_CACHE["at"] < 300
    ):
        return NEWS_CACHE["items"]

    response = http.get(
        NEWS_URL,
        timeout=15
    )

    response.raise_for_status()

    raw = response.json()
    items = []

    for item in raw if isinstance(raw, list) else []:

        if str(item.get("country", "")).upper() != "USD":
            continue

        if str(item.get("impact", "")).lower() != "high":
            continue

        date_text = (
            item.get("date")
            or item.get("datetime")
        )

        if not date_text:
            continue

        try:

            dt = datetime.fromisoformat(
                str(date_text).replace("Z", "+00:00")
            )

            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)

            dt = dt.astimezone(timezone.utc)

        except Exception:
            continue

        items.append({
            "time": dt,
            "title": str(
                item.get("title", "Важная новость США")
            ),
            "forecast": str(item.get("forecast", "—")),
            "previous": str(item.get("previous", "—"))
        })

    NEWS_CACHE.update({
        "at": now,
        "items": items
    })

    return items


def format_news():

    items = economic_news()
    now = datetime.now(timezone.utc)

    upcoming = [
        item for item in items
        if -15 <= (
            item["time"] - now
        ).total_seconds() / 60 <= 1440
    ]

    if not upcoming:

        return (
            "📰 GOLD AI PRO — НОВОСТИ\n\n"
            "На ближайшие 24 часа важных новостей "
            "USD не найдено."
        )

    lines = [
        "📰 GOLD AI PRO — НОВОСТИ",
        "━━━━━━━━━━━━━━━━━━"
    ]

    for item in sorted(
        upcoming,
        key=lambda z: z["time"]
    )[:12]:

        minutes = int(
            (item["time"] - now).total_seconds() / 60
        )

        if minutes < 0:
            when = "УЖЕ ВЫШЛА"

        elif minutes < 60:
            when = f"через {minutes} мин."

        else:
            when = item["time"].strftime(
                "%d.%m %H:%M UTC"
            )

        lines.append(
            f"\n🇺🇸 {item['title']}\n"
            f"⏰ {when}\n"
            f"Прогноз: {item['forecast']}\n"
            f"Предыдущее: {item['previous']}"
        )

    lines.append(
        "\n⚠️ Новость — не торговый сигнал."
    )

    return "\n".join(lines)


# ---------------- БОЛЬШОЙ ИМПУЛЬС ----------------

def detect_impulse():

    d = candles("5m", "5d")

    if len(d) < 30:
        return None

    previous = d.iloc[:-1]
    close = previous["close"]

    tr = pd.concat([
        previous["high"] - previous["low"],
        (previous["high"] - close.shift()).abs(),
        (previous["low"] - close.shift()).abs()
    ], axis=1).max(axis=1)

    atr = float(
        tr.ewm(
            alpha=1/14,
            adjust=False
        ).mean().iloc[-1]
    )

    x = d.iloc[-1]

    body = abs(
        float(x["close"]) - float(x["open"])
    )

    candle_range = (
        float(x["high"]) - float(x["low"])
    )

    if atr <= 0 or candle_range <= 0:
        return None

    body_ratio = body / candle_range

    if (
        candle_range < 1.6 * atr
        or body < atr
        or body_ratio < 0.65
    ):
        return None

    direction = (
        "ВВЕРХ 🟢"
        if x["close"] > x["open"]
        else "ВНИЗ 🔴"
    )

    return {
        "direction": direction,
        "time": str(x["time"]),
        "open": float(x["open"]),
        "close": float(x["close"]),
        "range_atr": candle_range / atr,
        "body_atr": body / atr,
        "key": str(x["time"])
    }


# ---------------- TELEGRAM ----------------

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):

    current = subscribers()
    current.add(update.effective_chat.id)
    save_subscribers(current)

    await update.message.reply_text(
        "🥇 GOLD AI PRO 4.0 АКТИВЕН\n\n"
        "/signal — торговый анализ\n"
        "/status — статус бота\n"
        "/trade — состояние активной сделки\n"
        "/auto_on — включить сообщения\n"
        "/auto_off — выключить сообщения\n"
        "/news — новости USD\n"
        "/help — помощь\n\n"
        "Ты добавлен в список получателей."
    )


async def signal_command(update: Update, context: ContextTypes.DEFAULT_TYPE):

    msg = await update.message.reply_text(
        "⏳ Анализирую золото..."
    )

    try:

        result = await asyncio.to_thread(
            analyze_market
        )

        message = format_signal(result)

        if result["side"] in ("BUY", "SELL"):

            if ACTIVE_TRADE is None:

                create_active_trade(result)

                message += (
                    "\n\n✅ СДЕЛКА ДОБАВЛЕНА "
                    "В АВТОМАТИЧЕСКОЕ СОПРОВОЖДЕНИЕ."
                )

            else:

                message += (
                    "\n\n⚠️ Уже есть активная сделка. "
                    "Новая сделка не добавлена."
                )

        await msg.edit_text(message)

    except Exception as exc:

        log.exception("Ошибка анализа")

        await msg.edit_text(
            f"⚠️ Ошибка анализа:\n{str(exc)[:700]}"
        )


async def news_command(update: Update, context: ContextTypes.DEFAULT_TYPE):

    try:

        text = await asyncio.to_thread(
            format_news
        )

        await update.message.reply_text(text)

    except Exception as exc:

        await update.message.reply_text(
            f"⚠️ Новости временно недоступны:\n{str(exc)[:500]}"
        )


async def trade_command(update: Update, context: ContextTypes.DEFAULT_TYPE):

    if ACTIVE_TRADE is None:

        await update.message.reply_text(
            "📭 Сейчас нет активной сделки."
        )

        return

    await update.message.reply_text(
        trade_progress(ACTIVE_TRADE)
    )


async def status_command(update: Update, context: ContextTypes.DEFAULT_TYPE):

    trade_status = (
        "Активная сделка есть"
        if ACTIVE_TRADE
        else "Активной сделки нет"
    )

    await update.message.reply_text(
        "🥇 GOLD AI PRO 4.0\n\n"
        "Статус: работает\n"
        "Режим: Telegram polling\n"
        f"Инструмент: {SYMBOL}\n"
        "Таймфреймы: M5 / M15 / H1 / H4\n"
        "Индикаторы: EMA, RSI, MACD, ATR\n"
        "Новости: USD High Impact\n"
        "Импульсы: M5\n"
        "Отслеживание: TP1 / TP2 / TP3 / SL\n"
        f"Сделка: {trade_status}\n"
        f"Подписчиков: {len(subscribers())}\n\n"
        "GC=F — фьючерсный ориентир."
    )


async def auto_on(update: Update, context: ContextTypes.DEFAULT_TYPE):

    current = subscribers()
    current.add(update.effective_chat.id)
    save_subscribers(current)

    await update.message.reply_text(
        "✅ Автоматические сообщения включены."
    )


async def auto_off(update: Update, context: ContextTypes.DEFAULT_TYPE):

    current = subscribers()
    current.discard(update.effective_chat.id)
    save_subscribers(current)

    await update.message.reply_text(
        "🔕 Автоматические сообщения выключены."
    )


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE):

    await update.message.reply_text(
        "🥇 GOLD AI PRO 4.0\n\n"
        "/start — запуск и подписка\n"
        "/signal — анализ золота\n"
        "/status — статус бота\n"
        "/trade — состояние сделки\n"
        "/auto_on — включить сообщения\n"
        "/auto_off — выключить сообщения\n"
        "/news — новости USD\n\n"
        "🟢 BUY / 🔴 SELL — сигналы\n"
        "📰 NEWS — важные новости\n"
        "⚡ BIG IMPULSE — сильное движение\n"
        "🎯 TP1 / TP2 / 🏆 TP3 — цели\n"
        "🛑 SL — стоп-лосс\n\n"
        "Сигналы не гарантируют прибыль."
    )


# ---------------- АВТО-СИГНАЛЫ ----------------

async def auto_signal_job(context: ContextTypes.DEFAULT_TYPE):

    global LAST_AUTO_KEY
    global ACTIVE_TRADE

    chats = subscribers()

    if not chats:
        return

    # Не создаём новую сделку, пока старая активна
    if ACTIVE_TRADE is not None:
        return

    try:

        result = await asyncio.to_thread(
            analyze_market
        )

        if result["side"] not in ("BUY", "SELL"):
            return

        if result["key"] == LAST_AUTO_KEY:
            return

        LAST_AUTO_KEY = result["key"]

        if not create_active_trade(result):
            save_state()
            return

        save_state()

        message = (
            format_signal(result)
            + "\n\n"
            "✅ СДЕЛКА ДОБАВЛЕНА В СОПРОВОЖДЕНИЕ."
        )

        await send_to_subscribers(
            context,
            message
        )

    except Exception:

        log.exception(
            "Ошибка автоматического анализа"
        )


# ---------------- НОВОСТИ + ИМПУЛЬС ----------------

async def news_impulse_job(context: ContextTypes.DEFAULT_TYPE):

    global LAST_IMPULSE_KEY
    global LAST_NEWS_ALERTS

    chats = subscribers()

    if not chats:
        return

    # НОВОСТИ USD
    try:

        items = await asyncio.to_thread(
            economic_news
        )

        now = datetime.now(timezone.utc)

        for item in items:

            delta = (
                item["time"] - now
            ).total_seconds() / 60

            if not -5 <= delta <= 30:
                continue

            key = (
                f"{item['title']}|"
                f"{item['time'].isoformat()}"
            )

            if key in LAST_NEWS_ALERTS:
                continue

            LAST_NEWS_ALERTS.add(key)

            when = (
                "уже опубликована"
                if delta < 0
                else f"через {int(delta)} мин."
            )

            message = (
                "📰 GOLD AI PRO — НОВОСТИ\n"
                "━━━━━━━━━━━━━━━━━━\n"
                f"🇺🇸 {item['title']}\n"
                f"⏰ {item['time'].strftime('%H:%M UTC')}\n"
                f"Статус: {when}\n\n"
                "⚠️ Возможна высокая волатильность золота.\n"
                "Жди реакции цены."
            )

            await send_to_subscribers(
                context,
                message
            )

        if len(LAST_NEWS_ALERTS) > 300:

            LAST_NEWS_ALERTS = set(
                list(LAST_NEWS_ALERTS)[-150:]
            )

        save_state()

    except Exception:

        log.exception(
            "Ошибка календаря новостей"
        )

    # СИЛЬНЫЙ ИМПУЛЬС
    try:

        impulse = await asyncio.to_thread(
            detect_impulse
        )

        if (
            impulse
            and impulse["key"] != LAST_IMPULSE_KEY
        ):

            LAST_IMPULSE_KEY = impulse["key"]
            save_state()

            message = (
                "⚡ GOLD AI PRO — СИЛЬНЫЙ ИМПУЛЬС\n"
                "━━━━━━━━━━━━━━━━━━\n"
                f"Направление: {impulse['direction']}\n"
                f"💰 Цена: {impulse['open']:.2f} → "
                f"{impulse['close']:.2f}\n"
                f"📊 Диапазон: {impulse['range_atr']:.1f} ATR\n"
                f"⚡ Тело: {impulse['body_atr']:.1f} ATR\n\n"
                "⚠️ Это сильное движение, "
                "а не команда BUY или SELL."
            )

            await send_to_subscribers(
                context,
                message
            )

    except Exception:

        log.exception(
            "Ошибка проверки импульса"
        )


# ---------------- ЗАПУСК ФОНОВЫХ ЗАДАЧ ----------------

async def post_init(application: Application):

    application.job_queue.run_repeating(
        auto_signal_job,
        interval=AUTO_SECONDS,
        first=45,
        name="gold_auto_signal"
    )

    application.job_queue.run_repeating(
        news_impulse_job,
        interval=NEWS_SECONDS,
        first=90,
        name="gold_news_impulse"
    )

    application.job_queue.run_repeating(
        trade_tracker_job,
        interval=TRACK_SECONDS,
        first=120,
        name="gold_trade_tracker"
    )

    log.info("GOLD AI PRO 4.0 запущен")
    log.info("Автоматическое сопровождение TP/SL включено")


# ---------------- MAIN ----------------

def main():

    if not BOT_TOKEN:

        raise RuntimeError(
            "Добавь BOT_TOKEN в Render Environment"
        )

    load_state()

    application = (
        Application.builder()
        .token(BOT_TOKEN)
        .post_init(post_init)
        .build()
    )

    application.add_handler(
        CommandHandler("start", start)
    )

    application.add_handler(
        CommandHandler("signal", signal_command)
    )

    application.add_handler(
        CommandHandler("status", status_command)
    )

    application.add_handler(
        CommandHandler("trade", trade_command)
    )

    application.add_handler(
        CommandHandler("auto_on", auto_on)
    )

    application.add_handler(
        CommandHandler("auto_off", auto_off)
    )

    application.add_handler(
        CommandHandler("news", news_command)
    )

    application.add_handler(
        CommandHandler("help", help_command)
    )

    log.info("Запуск Telegram polling...")

    application.run_polling(
        drop_pending_updates=True,
        allowed_updates=Update.ALL_TYPES
    )


if __name__ == "__main__":
    main()
