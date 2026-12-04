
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

# =========================================================
# GOLD AI PRO 5.0 — PREMIUM SNIPER
# Private Telegram bot
# Automatic signals + news + impulse + TP/SL + pip statistics
# =========================================================

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
OWNER_TELEGRAM_ID = os.getenv("OWNER_TELEGRAM_ID", "").strip()

SYMBOL = os.getenv("YAHOO_SYMBOL", "GC=F").strip() or "GC=F"

# Интервалы
AUTO_SECONDS = 300
NEWS_SECONDS = 300
TRACK_SECONDS = 60

# Пипс золота: 0.01 изменения цены
PIP_SIZE = 0.01

MAX_TRACK_CANDLE_AGE = 15
MAX_SIGNAL_AGE = 30

# SNIPER — более строгие условия
MIN_TOTAL_SCORE = 18

NEWS_URL = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"

STATE_FILE = "gold_ai_state.json"

CANDLE_CACHE = {}
NEWS_CACHE = {"at": 0, "items": []}

LAST_AUTO_KEY = None
LAST_IMPULSE_KEY = None
LAST_NEWS_ALERTS = set()

ACTIVE_TRADE = None
CLOSED_TRADES = []
AUTO_ENABLED = True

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


# =========================================================
# PRIVATE ACCESS
# =========================================================

def configured_owner():
    try:
        return int(OWNER_TELEGRAM_ID)
    except (ValueError, TypeError):
        return None


def is_owner(update):
    owner = configured_owner()

    if owner is None:
        return False

    if not update.effective_user or not update.effective_chat:
        return False

    if update.effective_chat.type != "private":
        return False

    return update.effective_user.id == owner


async def owner_only(update, context):
    if is_owner(update):
        return True

    if configured_owner() is None:
        message = (
            "🔐 GOLD AI PRO PREMIUM\n\n"
            "Сначала настрой OWNER_TELEGRAM_ID в Render.\n"
            "Узнать свой ID: отправь команду /id."
        )
    else:
        message = "🔒 Доступ закрыт. Это личный бот владельца."

    if update.effective_message:
        await update.effective_message.reply_text(message)

    return False


def main_keyboard():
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


# =========================================================
# SAVE / LOAD
# =========================================================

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


def load_state():
    global LAST_AUTO_KEY
    global LAST_IMPULSE_KEY
    global LAST_NEWS_ALERTS
    global ACTIVE_TRADE
    global CLOSED_TRADES
    global AUTO_ENABLED

    state = read_json(STATE_FILE, {})

    LAST_AUTO_KEY = state.get("last_auto_key")
    LAST_IMPULSE_KEY = state.get("last_impulse_key")

    LAST_NEWS_ALERTS = set(
        state.get("last_news_alerts", [])
    )

    ACTIVE_TRADE = state.get("active_trade")
    CLOSED_TRADES = state.get("closed_trades", [])

    AUTO_ENABLED = state.get("auto_enabled", True)


def save_state():
    write_json(
        STATE_FILE,
        {
            "last_auto_key": LAST_AUTO_KEY,
            "last_impulse_key": LAST_IMPULSE_KEY,
            "last_news_alerts": list(LAST_NEWS_ALERTS)[-300:],
            "active_trade": ACTIVE_TRADE,
            "closed_trades": CLOSED_TRADES[-5000:],
            "auto_enabled": AUTO_ENABLED,
        }
    )


# =========================================================
# TELEGRAM MESSAGE
# =========================================================

async def send_owner(context, message):
    owner = configured_owner()

    if owner is None:
        log.warning("OWNER_TELEGRAM_ID не настроен")
        return

    try:
        await context.bot.send_message(
            chat_id=owner,
            text=message
        )
    except Exception:
        log.exception("Ошибка отправки владельцу")


# =========================================================
# MARKET DATA
# =========================================================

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

        # Последняя свеча может быть незакрытой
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
            log.warning("Используется старый кэш свечей")
            return old["df"].copy()

        raise DataError(f"Yahoo Finance: {exc}")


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


# =========================================================
# INDICATORS
# =========================================================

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
        alpha=1 / 14, adjust=False
    ).mean()

    loss = (-delta.clip(upper=0)).ewm(
        alpha=1 / 14, adjust=False
    ).mean()

    rs = gain / loss.replace(0, 1e-10)
    d["rsi"] = 100 - 100 / (1 + rs)

    macd = (
        close.ewm(span=12, adjust=False).mean()
        - close.ewm(span=26, adjust=False).mean()
    )

    d["macd"] = macd
    d["macd_signal"] = macd.ewm(
        span=9, adjust=False
    ).mean()

    previous = close.shift(1)

    tr = pd.concat(
        [
            d["high"] - d["low"],
            (d["high"] - previous).abs(),
            (d["low"] - previous).abs(),
        ],
        axis=1
    ).max(axis=1)

    d["atr"] = tr.ewm(
        alpha=1 / 14, adjust=False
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
        reasons.append(f"RSI {x.rsi:.1f}: нейтральный")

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
        "reasons": reasons,
    }


# =========================================================
# MARKET ANALYSIS — SNIPER
# =========================================================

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

    # Более строгий фильтр BUY
    buy_ok = (
        total >= MIN_TOTAL_SCORE
        and m5["score"] >= 3
        and m15["score"] >= 4
        and h1["score"] >= 2
        and h4["score"] >= 1
        and m15["rsi"] < 75
    )

    # Более строгий фильтр SELL
    sell_ok = (
        total <= -MIN_TOTAL_SCORE
        and m5["score"] <= -3
        and m15["score"] <= -4
        and h1["score"] <= -2
        and h4["score"] <= -1
        and m15["rsi"] > 25
    )

    if buy_ok:
        side = "BUY"

    elif sell_ok:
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

    if age > MAX_SIGNAL_AGE:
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


# =========================================================
# PREMIUM SIGNAL MESSAGE
# =========================================================

def format_signal(x):
    if x["side"] == "BUY":
        title = "🟢 BUY — ПОКУПКА"

    elif x["side"] == "SELL":
        title = "🔴 SELL — ПРОДАЖА"

    else:
        title = "🟡 WAIT — ОЖИДАНИЕ"

    lines = [
        "🥇 GOLD AI PRO",
        "✦ PREMIUM SNIPER ✦",
        "━━━━━━━━━━━━━━━━━━",
        title,
        "━━━━━━━━━━━━━━━━━━",
        f"💰 Цена входа: {x['entry']:.2f}",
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
            f"⏱ Свежесть данных: {x['age']} мин.",
            "",
            "📡 Режим: SNIPER",
            "🎯 Автоматическое сопровождение включено",
        ]

    else:
        lines += [
            "",
            "⏳ Подтверждения нет.",
            "🚫 Вход не рекомендуется.",
            "⌛ Ожидаем следующую возможность.",
            f"📊 Сила рынка: {x['total']:+.1f}",
        ]

    lines += [
        "",
        "━━━━━━━━━━━━━━━━━━",
        f"🕒 {x['now']}",
        f"📈 Источник: {SYMBOL}",
        "⚠️ GC=F — фьючерсный ориентир,",
        "не точная котировка XAUUSD брокера.",
    ]

    return "\n".join(lines)


# =========================================================
# TRADE MANAGEMENT
# =========================================================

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
        "created_at": datetime.now(timezone.utc).isoformat(),
        "signal_key": result["key"],
    }

    save_state()
    return True


def trade_progress(trade):
    tp1 = "✅ ПРОЙДЕН" if trade["hit_tp1"] else "⏳ ОЖИДАНИЕ"
    tp2 = "✅ ПРОЙДЕН" if trade["hit_tp2"] else "⏳ ОЖИДАНИЕ"
    tp3 = "✅ ПРОЙДЕН" if trade["hit_tp3"] else "⏳ ОЖИДАНИЕ"

    return (
        "🥇 GOLD AI PRO — PREMIUM\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"Направление: {trade['side']}\n"
        f"💰 Вход: {trade['entry']:.2f}\n\n"
        f"🛡 SL: {trade['sl']:.2f}\n"
        f"🎯 TP1: {trade['tp1']:.2f} — {tp1}\n"
        f"🎯 TP2: {trade['tp2']:.2f} — {tp2}\n"
        f"🏆 TP3: {trade['tp3']:.2f} — {tp3}"
    )


def calculate_pips(trade, exit_price):
    direction = 1 if trade["side"] == "BUY" else -1

    difference = (
        (float(exit_price) - float(trade["entry"]))
        * direction
    )

    return round(difference / PIP_SIZE, 1)


def close_trade(exit_price, exit_reason):
    global ACTIVE_TRADE
    global CLOSED_TRADES

    if not ACTIVE_TRADE:
        return None

    trade = dict(ACTIVE_TRADE)

    pips = calculate_pips(trade, exit_price)

    record = {
        "side": trade["side"],
        "entry": float(trade["entry"]),
        "exit": float(exit_price),
        "pips": pips,
        "reason": exit_reason,
        "created_at": trade["created_at"],
        "closed_at": datetime.now(timezone.utc).isoformat(),
        "hit_tp1": trade["hit_tp1"],
        "hit_tp2": trade["hit_tp2"],
        "hit_tp3": trade["hit_tp3"],
    }

    CLOSED_TRADES.append(record)
    CLOSED_TRADES = CLOSED_TRADES[-5000:]

    ACTIVE_TRADE = None
    save_state()

    return record


def format_closed_trade(record):
    pips = record["pips"]

    result_icon = "🟢" if pips >= 0 else "🔴"
    result_word = "ПРИБЫЛЬ" if pips >= 0 else "УБЫТОК"

    return (
        "🥇 GOLD AI PRO — СДЕЛКА ЗАКРЫТА\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"{result_icon} {record['side']} — {result_word}\n\n"
        f"💰 Вход: {record['entry']:.2f}\n"
        f"🏁 Выход: {record['exit']:.2f}\n"
        f"📊 Результат: {pips:+.1f} пипсов\n"
        f"📌 Причина закрытия: {record['reason']}\n\n"
        f"🎯 TP1: {'✅' if record['hit_tp1'] else '—'}\n"
        f"🎯 TP2: {'✅' if record['hit_tp2'] else '—'}\n"
        f"🏆 TP3: {'✅' if record['hit_tp3'] else '—'}"
    )


# =========================================================
# PIP STATISTICS
# =========================================================

def period_stats(days=None, month=False):
    now = datetime.now(timezone.utc)

    selected = []

    for trade in CLOSED_TRADES:
        try:
            closed = datetime.fromisoformat(
                trade["closed_at"]
            )

            if closed.tzinfo is None:
                closed = closed.replace(tzinfo=timezone.utc)

        except Exception:
            continue

        if month:
            if (
                closed.year == now.year
                and closed.month == now.month
            ):
                selected.append(trade)

        elif days is not None:
            if now - closed <= timedelta(days=days):
                selected.append(trade)

        else:
            selected.append(trade)

    total = len(selected)
    wins = sum(1 for t in selected if t["pips"] > 0)
    losses = sum(1 for t in selected if t["pips"] < 0)
    pips = sum(float(t["pips"]) for t in selected)

    winrate = (wins / total * 100) if total else 0

    return {
        "total": total,
        "wins": wins,
        "losses": losses,
        "pips": round(pips, 1),
        "winrate": round(winrate, 1),
    }


def format_stats():
    day = period_stats(days=1)
    week = period_stats(days=7)
    month = period_stats(month=True)
    all_time = period_stats()

    def row(name, data):
        icon = "🟢" if data["pips"] >= 0 else "🔴"

        return (
            f"{name}\n"
            f"Сделок: {data['total']} | "
            f"Плюс: {data['wins']} | "
            f"Минус: {data['losses']}\n"
            f"{icon} Результат: {data['pips']:+.1f} пипсов\n"
            f"🎯 Успешность: {data['winrate']:.1f}%"
        )

    return (
        "🥇 GOLD AI PRO\n"
        "✦ PREMIUM STATISTICS ✦\n"
        "━━━━━━━━━━━━━━━━━━\n\n"
        + row("📅 СЕГОДНЯ", day)
        + "\n\n"
        + row("📆 7 ДНЕЙ", week)
        + "\n\n"
        + row("🗓 ТЕКУЩИЙ МЕСЯЦ", month)
        + "\n\n"
        + row("🏆 ВСЁ ВРЕМЯ", all_time)
        + "\n\n"
        "━━━━━━━━━━━━━━━━━━\n"
        "📌 Расчёт по движению цены GC=F.\n"
        "Это не отчёт о реальных исполненных ордерах."
    )


def format_history():
    if not CLOSED_TRADES:
        return "📭 История закрытых сделок пока пустая."

    lines = [
        "🥇 GOLD AI PRO — ИСТОРИЯ",
        "━━━━━━━━━━━━━━━━━━"
    ]

    for trade in reversed(CLOSED_TRADES[-10:]):
        icon = "🟢" if trade["pips"] >= 0 else "🔴"

        lines.append(
            f"\n{icon} {trade['side']} "
            f"{trade['pips']:+.1f} пипсов\n"
            f"Вход {trade['entry']:.2f} → "
            f"Выход {trade['exit']:.2f}\n"
            f"{trade['reason']}"
        )

    return "\n".join(lines)


# =========================================================
# TP / SL TRACKER
# =========================================================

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

        if candle_time == trade.get("last_checked_candle"):
            return

        candle_age = (
            datetime.now(timezone.utc)
            - candle["time"].to_pydatetime()
        ).total_seconds() / 60

        if candle_age > MAX_TRACK_CANDLE_AGE:
            log.warning("Свеча слишком старая для сопровождения")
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

        # Если одна свеча задела и SL, и TP,
        # выбираем консервативный вариант — SL.
        if stop_hit:
            trade["hit_sl"] = True

            record = close_trade(
                trade["sl"],
                "STOP LOSS"
            )

            if record:
                await send_owner(
                    context,
                    "🛑 STOP LOSS СРАБОТАЛ\n\n"
                    + format_closed_trade(record)
                    + "\n\n"
                    + format_stats()
                )

            return

        if tp1_hit and not trade["hit_tp1"]:
            trade["hit_tp1"] = True
            save_state()

            await send_owner(
                context,
                "🥇 GOLD AI PRO — TP1 ДОСТИГНУТ ✅\n"
                "━━━━━━━━━━━━━━━━━━\n"
                f"Цена: {trade['tp1']:.2f}\n\n"
                + trade_progress(trade)
            )

        if tp2_hit and not trade["hit_tp2"]:
            trade["hit_tp2"] = True
            save_state()

            await send_owner(
                context,
                "🥇 GOLD AI PRO — TP2 ДОСТИГНУТ ✅\n"
                "━━━━━━━━━━━━━━━━━━\n"
                f"Цена: {trade['tp2']:.2f}\n\n"
                + trade_progress(trade)
            )

        if tp3_hit and not trade["hit_tp3"]:
            trade["hit_tp3"] = True
            save_state()

            record = close_trade(
                trade["tp3"],
                "TAKE PROFIT 3"
            )

            if record:
                await send_owner(
                    context,
                    "🏆 GOLD AI PRO — ВСЕ ЦЕЛИ ДОСТИГНУТЫ!\n\n"
                    + format_closed_trade(record)
                    + "\n\n"
                    + format_stats()
                )

            return

        save_state()

    except Exception:
        log.exception("Ошибка сопровождения сделки")


# =========================================================
# ECONOMIC NEWS
# =========================================================

def economic_news():
    now = time.time()

    if (
        NEWS_CACHE["items"]
        and now - NEWS_CACHE["at"] < 300
    ):
        return NEWS_CACHE["items"]

    response = http.get(NEWS_URL, timeout=15)
    response.raise_for_status()

    raw = response.json()
    items = []

    for item in raw if isinstance(raw, list) else []:
        if str(item.get("country", "")).upper() != "USD":
            continue

        if str(item.get("impact", "")).lower() != "high":
            continue

        date_text = item.get("date") or item.get("datetime")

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
            "previous": str(item.get("previous", "—")),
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
            "🥇 GOLD AI PRO — PREMIUM NEWS\n"
            "━━━━━━━━━━━━━━━━━━\n"
            "На ближайшие 24 часа важных новостей USD не найдено."
        )

    lines = [
        "🥇 GOLD AI PRO — PREMIUM NEWS",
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
            when = item["time"].strftime("%d.%m %H:%M UTC")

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


# =========================================================
# BIG IMPULSE
# =========================================================

def detect_impulse():
    d = candles("5m", "5d")

    if len(d) < 30:
        return None

    previous = d.iloc[:-1]
    close = previous["close"]

    tr = pd.concat(
        [
            previous["high"] - previous["low"],
            (previous["high"] - close.shift()).abs(),
            (previous["low"] - close.shift()).abs(),
        ],
        axis=1
    ).max(axis=1)

    atr = float(
        tr.ewm(
            alpha=1 / 14,
            adjust=False
        ).mean().iloc[-1]
    )

    x = d.iloc[-1]

    body = abs(float(x["close"]) - float(x["open"]))
    candle_range = float(x["high"]) - float(x["low"])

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
        "key": str(x["time"]),
    }


# =========================================================
# TELEGRAM COMMANDS
# =========================================================

async def id_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id

    await update.message.reply_text(
        "🆔 Твой Telegram ID:\n"
        f"`{user_id}`\n\n"
        "Скопируй число и добавь его в Render → Environment:\n"
        "OWNER_TELEGRAM_ID",
        parse_mode="Markdown"
    )


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await owner_only(update, context):
        return

    await update.message.reply_text(
        "🥇 GOLD AI PRO 5.0\n"
        "✦ PREMIUM EDITION ✦\n"
        "━━━━━━━━━━━━━━━━━━\n\n"
        "🟢 Личный доступ подтверждён.\n"
        "📡 Автоматический анализ активен.\n"
        "🎯 Сопровождение TP/SL активно.\n"
        "💰 Статистика пипсов включена.\n\n"
        "Выбирай действие в меню ниже.",
        reply_markup=main_keyboard()
    )


async def signal_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await owner_only(update, context):
        return

    msg = await update.message.reply_text(
        "🥇 PREMIUM SNIPER\n⏳ Анализирую рынок..."
    )

    try:
        result = await asyncio.to_thread(analyze_market)
        message = format_signal(result)

        if result["side"] in ("BUY", "SELL"):
            if ACTIVE_TRADE is None:
                create_active_trade(result)

                message += (
                    "\n\n✅ Сделка добавлена в сопровождение."
                )
            else:
                message += (
                    "\n\n⚠️ Уже есть активная сделка. "
                    "Новая не добавлена."
                )

        await msg.edit_text(message)

    except Exception as exc:
        log.exception("Ошибка анализа")

        await msg.edit_text(
            f"⚠️ Ошибка анализа:\n{str(exc)[:500]}"
        )


async def news_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await owner_only(update, context):
        return

    try:
        text = await asyncio.to_thread(format_news)
        await update.message.reply_text(text)

    except Exception as exc:
        await update.message.reply_text(
            f"⚠️ Новости временно недоступны:\n{str(exc)[:400]}"
        )


async def trade_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await owner_only(update, context):
        return

    if ACTIVE_TRADE is None:
        await update.message.reply_text(
            "📭 Активной сделки сейчас нет.",
            reply_markup=main_keyboard()
        )
        return

    await update.message.reply_text(
        trade_progress(ACTIVE_TRADE),
        reply_markup=main_keyboard()
    )


async def stats_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await owner_only(update, context):
        return

    await update.message.reply_text(
        format_stats(),
        reply_markup=main_keyboard()
    )


async def history_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await owner_only(update, context):
        return

    await update.message.reply_text(
        format_history(),
        reply_markup=main_keyboard()
    )


async def status_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await owner_only(update, context):
        return

    trade_status = (
        "🟢 Активная сделка"
        if ACTIVE_TRADE
        else "⚪ Нет активной сделки"
    )

    auto_status = (
        "🟢 ВКЛЮЧЕН"
        if AUTO_ENABLED
        else "🔕 ВЫКЛЮЧЕН"
    )

    await update.message.reply_text(
        "🥇 GOLD AI PRO 5.0\n"
        "✦ PREMIUM SYSTEM STATUS ✦\n"
        "━━━━━━━━━━━━━━━━━━\n"
        "Статус: 🟢 Работает\n"
        f"Инструмент: {SYMBOL}\n"
        "Таймфреймы: M5 / M15 / H1 / H4\n"
        "Индикаторы: EMA / RSI / MACD / ATR\n"
        f"Автоматические сигналы: {auto_status}\n"
        "Частота анализа: 5 минут\n"
        "Новости USD: каждые 5 минут\n"
        "Импульс M5: включён\n"
        "TP/SL: автоматическое сопровождение\n"
        f"Сделка: {trade_status}\n"
        f"Закрытых сделок: {len(CLOSED_TRADES)}\n"
        "Доступ: PRIVATE\n\n"
        "GC=F — фьючерсный ориентир, не котировка брокера.",
        reply_markup=main_keyboard()
    )


async def auto_on(update: Update, context: ContextTypes.DEFAULT_TYPE):
    global AUTO_ENABLED

    if not await owner_only(update, context):
        return

    AUTO_ENABLED = True
    save_state()

    await update.message.reply_text(
        "🟢 PREMIUM AUTO ВКЛЮЧЕН\n"
        "Сигналы, новости и импульсы будут приходить автоматически.",
        reply_markup=main_keyboard()
    )


async def auto_off(update: Update, context: ContextTypes.DEFAULT_TYPE):
    global AUTO_ENABLED

    if not await owner_only(update, context):
        return

    AUTO_ENABLED = False
    save_state()

    await update.message.reply_text(
        "🔕 Автоматические сигналы, новости и импульсы выключены.\n"
        "Сопровождение уже открытой сделки продолжает работать.",
        reply_markup=main_keyboard()
    )


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await owner_only(update, context):
        return

    await update.message.reply_text(
        "🥇 GOLD AI PRO 5.0 — PREMIUM\n"
        "━━━━━━━━━━━━━━━━━━\n"
        "/start — главное меню\n"
        "/id — узнать Telegram ID\n"
        "/signal — анализ рынка\n"
        "/trade — активная сделка\n"
        "/stats — статистика пипсов\n"
        "/history — история сделок\n"
        "/news — новости USD\n"
        "/status — статус системы\n"
        "/auto_on — включить авто\n"
        "/auto_off — выключить авто\n\n"
        "Автоматический анализ: каждые 5 минут.\n"
        "Сопровождение: TP1 / TP2 / TP3 / SL.\n"
        "Пипс золота в расчёте: 0.01.\n\n"
        "⚠️ Бот не открывает ордера у брокера.\n"
        "Сигналы не гарантируют прибыль.",
        reply_markup=main_keyboard()
    )


# =========================================================
# MENU BUTTONS
# =========================================================

async def menu_router(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await owner_only(update, context):
        return

    text = (update.message.text or "").strip()

    if text == "📡 СИГНАЛ":
        await signal_command(update, context)

    elif text == "📊 АНАЛИЗ":
        await signal_command(update, context)

    elif text == "🎯 МОЯ СДЕЛКА":
        await trade_command(update, context)

    elif text == "💰 СТАТИСТИКА":
        await stats_command(update, context)

    elif text == "📰 НОВОСТИ":
        await news_command(update, context)

    elif text == "⚡ ИМПУЛЬС":
        try:
            impulse = await asyncio.to_thread(detect_impulse)

            if not impulse:
                await update.message.reply_text(
                    "⚡ Сильный импульс сейчас не обнаружен."
                )
            else:
                await update.message.reply_text(
                    "⚡ GOLD AI PRO — BIG IMPULSE\n"
                    "━━━━━━━━━━━━━━━━━━\n"
                    f"Направление: {impulse['direction']}\n"
                    f"Цена: {impulse['open']:.2f} → "
                    f"{impulse['close']:.2f}\n"
                    f"Диапазон: {impulse['range_atr']:.1f} ATR\n"
                    f"Тело: {impulse['body_atr']:.1f} ATR\n\n"
                    "Это предупреждение, не торговый сигнал."
                )

        except Exception as exc:
            await update.message.reply_text(
                f"⚠️ Импульс недоступен: {str(exc)[:300]}"
            )

    elif text == "🟢 АВТО ВКЛ":
        await auto_on(update, context)

    elif text == "🔕 АВТО ВЫКЛ":
        await auto_off(update, context)

    elif text == "ℹ️ СТАТУС":
        await status_command(update, context)

    elif text == "❓ ПОМОЩЬ":
        await help_command(update, context)


# =========================================================
# AUTOMATIC SIGNALS
# =========================================================

async def auto_signal_job(context: ContextTypes.DEFAULT_TYPE):
    global LAST_AUTO_KEY

    if not AUTO_ENABLED:
        return

    if configured_owner() is None:
        return

    # Не открываем новую виртуальную сделку,
    # пока предыдущая не закрыта.
    if ACTIVE_TRADE is not None:
        return

    try:
        result = await asyncio.to_thread(analyze_market)

        if result["side"] not in ("BUY", "SELL"):
            return

        if result["key"] == LAST_AUTO_KEY:
            return

        if not create_active_trade(result):
            return

        LAST_AUTO_KEY = result["key"]
        save_state()

        await send_owner(
            context,
            format_signal(result)
            + "\n\n✅ Сделка добавлена в сопровождение."
        )

    except Exception:
        log.exception("Ошибка автоматического анализа")


# =========================================================
# AUTOMATIC NEWS + IMPULSE
# =========================================================

async def news_impulse_job(context: ContextTypes.DEFAULT_TYPE):
    global LAST_IMPULSE_KEY
    global LAST_NEWS_ALERTS

    if not AUTO_ENABLED:
        return

    if configured_owner() is None:
        return

    # NEWS
    try:
        items = await asyncio.to_thread(economic_news)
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
                "УЖЕ ОПУБЛИКОВАНА"
                if delta < 0
                else f"через {int(delta)} мин."
            )

            message = (
                "🥇 GOLD AI PRO — PREMIUM NEWS\n"
                "━━━━━━━━━━━━━━━━━━\n"
                f"🇺🇸 {item['title']}\n"
                f"⏰ {item['time'].strftime('%H:%M UTC')}\n"
                f"Статус: {when}\n\n"
                "⚠️ Возможна высокая волатильность золота.\n"
                "Не входи только на основании новости."
            )

            await send_owner(context, message)

        if len(LAST_NEWS_ALERTS) > 300:
            LAST_NEWS_ALERTS = set(
                list(LAST_NEWS_ALERTS)[-150:]
            )

        save_state()

    except Exception:
        log.exception("Ошибка календаря новостей")

    # IMPULSE
    try:
        impulse = await asyncio.to_thread(detect_impulse)

        if (
            impulse
            and impulse["key"] != LAST_IMPULSE_KEY
        ):
            LAST_IMPULSE_KEY = impulse["key"]
            save_state()

            message = (
                "🥇 GOLD AI PRO — BIG IMPULSE\n"
                "━━━━━━━━━━━━━━━━━━\n"
                f"Направление: {impulse['direction']}\n"
                f"💰 Цена: {impulse['open']:.2f} → "
                f"{impulse['close']:.2f}\n"
                f"📊 Диапазон: {impulse['range_atr']:.1f} ATR\n"
                f"⚡ Тело: {impulse['body_atr']:.1f} ATR\n\n"
                "⚠️ Сильное движение — не команда BUY/SELL."
            )

            await send_owner(context, message)

    except Exception:
        log.exception("Ошибка проверки импульса")


# =========================================================
# SCHEDULER
# =========================================================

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

    log.info("GOLD AI PRO 5.0 PREMIUM запущен")
    log.info("Автоматические сигналы: каждые 5 минут")
    log.info("Сопровождение TP/SL включено")
    log.info("Статистика пипсов включена")


# =========================================================
# MAIN
# =========================================================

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

    application.add_handler(CommandHandler("id", id_command))
    application.add_handler(CommandHandler("start", start))
    application.add_handler(CommandHandler("signal", signal_command))
    application.add_handler(CommandHandler("news", news_command))
    application.add_handler(CommandHandler("trade", trade_command))
    application.add_handler(CommandHandler("stats", stats_command))
    application.add_handler(CommandHandler("history", history_command))
    application.add_handler(CommandHandler("status", status_command))
    application.add_handler(CommandHandler("auto_on", auto_on))
    application.add_handler(CommandHandler("auto_off", auto_off))
    application.add_handler(CommandHandler("help", help_command))

    application.add_handler(
        MessageHandler(
            filters.TEXT & ~filters.COMMAND,
            menu_router
        )
    )

    log.info("Запуск GOLD AI PRO 5.0 PREMIUM...")

    application.run_polling(
        drop_pending_updates=True,
        allowed_updates=Update.ALL_TYPES
    )


if __name__ == "__main__":
    main()
