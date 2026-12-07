
import os
import time
import json
import logging
import asyncio
import threading
from datetime import datetime, timezone

import requests

from telegram import Update, ReplyKeyboardMarkup
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    ContextTypes,
    filters,
)

# ==========================================================
# GOLD AI PRO 11.0 ELITE
# XAUUSD.s BROKER / XAU/USD DATA
# ==========================================================

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
CHAT_ID = os.getenv("CHAT_ID", "").strip()

TWELVE_KEY = (
    os.getenv("TWELVE_DATA_API_KEY", "").strip()
    or os.getenv("TWELVE_DATA_A", "").strip()
)

DATA_SYMBOL = os.getenv("GOLD_SYMBOL", "XAU/USD").strip()

SCAN_SECONDS = max(
    300,
    int(os.getenv("SCAN_SECONDS", "900"))
)

STATE_FILE = os.getenv(
    "STATE_FILE",
    "/tmp/gold_ai_state.json"
)

VERSION = "11.0 ELITE"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s"
)

log = logging.getLogger("GOLD_AI_PRO")

HTTP = requests.Session()
HTTP.headers.update({
    "User-Agent": "GOLD-AI-PRO/11.0",
    "Accept": "application/json"
})

KEYBOARD = ReplyKeyboardMarkup(
    [
        ["📊 СИГНАЛ", "🚀 ИМПУЛЬС"],
        ["📰 НОВОСТИ", "🛡 МОЯ СДЕЛКА"],
        ["ℹ️ СТАТУС"]
    ],
    resize_keyboard=True
)

FRAMES = {
    "M5": {
        "interval": "5min",
        "max_age": 900,
        "outputsize": 220
    },
    "M15": {
        "interval": "15min",
        "max_age": 1800,
        "outputsize": 220
    },
    "H1": {
        "interval": "1h",
        "max_age": 5400,
        "outputsize": 220
    },
    "H4": {
        "interval": "4h",
        "max_age": 16200,
        "outputsize": 220
    }
}

NEWS_URL = (
    "https://news.google.com/rss/search?"
    "q=gold+OR+Federal+Reserve+OR+US+inflation"
    "+OR+NFP+when:1d&hl=en-US&gl=US&ceid=US:en"
)

NEWS_UP = [
    "gold rises", "gold gains", "gold jumps",
    "dollar falls", "dollar weakens",
    "rate cut", "yields fall",
    "safe haven demand"
]

NEWS_DOWN = [
    "gold falls", "gold drops", "gold declines",
    "dollar rises", "dollar strengthens",
    "rate hike", "yields rise"
]

STATE_LOCK = threading.Lock()


# ==========================================================
# СОСТОЯНИЕ
# ==========================================================

def load_state():
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        data = {}

    if not isinstance(data, dict):
        data = {}

    data.setdefault("subscribers", [])
    data.setdefault("active_trade", None)
    data.setdefault("last_signal", "")
    data.setdefault("last_signal_time", 0)
    data.setdefault("last_impulse", "")
    data.setdefault("last_impulse_time", 0)
    data.setdefault("last_error_notice", 0)

    return data


STATE = load_state()


def save_state():
    with STATE_LOCK:
        try:
            temp = STATE_FILE + ".tmp"

            with open(temp, "w", encoding="utf-8") as f:
                json.dump(
                    STATE,
                    f,
                    ensure_ascii=False
                )

            os.replace(temp, STATE_FILE)

        except Exception:
            log.exception("State save error")


def add_subscriber(chat_id):
    with STATE_LOCK:
        if chat_id not in STATE["subscribers"]:
            STATE["subscribers"].append(chat_id)

    save_state()


# ==========================================================
# TWELVE DATA — КОТИРОВКИ
# ==========================================================

def fetch_candles(name):
    if not TWELVE_KEY:
        raise RuntimeError(
            "Нет TWELVE_DATA_API_KEY в Environment Render"
        )

    cfg = FRAMES[name]

    params = {
        "symbol": DATA_SYMBOL,
        "interval": cfg["interval"],
        "outputsize": cfg["outputsize"],
        "timezone": "UTC",
        "apikey": TWELVE_KEY
    }

    response = HTTP.get(
        "https://api.twelvedata.com/time_series",
        params=params,
        timeout=25
    )

    response.raise_for_status()

    data = response.json()

    if data.get("status") == "error" or data.get("code"):
        raise RuntimeError(
            "Twelve Data: " +
            str(data.get("message", data))
        )

    values = data.get("values")

    if not isinstance(values, list):
        raise RuntimeError(
            "Источник не вернул свечи: " + str(data)
        )

    candles = []

    for item in reversed(values):
        try:
            dt = datetime.strptime(
                item["datetime"],
                "%Y-%m-%d %H:%M:%S"
            ).replace(tzinfo=timezone.utc)

            candle = {
                "time": int(dt.timestamp()),
                "open": float(item["open"]),
                "high": float(item["high"]),
                "low": float(item["low"]),
                "close": float(item["close"]),
                "volume": float(item.get("volume") or 0)
            }

            if (
                candle["high"] < candle["low"]
                or candle["high"] <= 0
                or candle["low"] <= 0
            ):
                continue

            candles.append(candle)

        except (ValueError, TypeError, KeyError):
            continue

    if len(candles) < 205:
        raise RuntimeError(
            f"{name}: недостаточно свечей ({len(candles)})"
        )

    now = int(time.time())

    interval_seconds = {
        "M5": 300,
        "M15": 900,
        "H1": 3600,
        "H4": 14400
    }[name]

    # Проверяем возраст последней полученной свечи.
    age = now - candles[-1]["time"]

    if age < -120:
        raise RuntimeError(
            f"{name}: время свечи из будущего"
        )

    if age > cfg["max_age"]:
        raise RuntimeError(
            f"{name}: устаревшие данные ({age // 60} мин.)"
        )

    # Убираем незакрытую свечу.
    closed = [
        c for c in candles
        if c["time"] + interval_seconds <= now
    ]

    if len(closed) < 205:
        raise RuntimeError(
            f"{name}: недостаточно закрытых свечей"
        )

    log.info(
        "%s: получено %s закрытых свечей",
        name,
        len(closed)
    )

    return closed


def get_all_market_data():
    result = {}

    for name in ["M5", "M15", "H1", "H4"]:
        result[name] = fetch_candles(name)

    return result


# ==========================================================
# ИНДИКАТОРЫ
# ==========================================================

def ema(values, period):
    if len(values) < period:
        raise RuntimeError("Недостаточно данных EMA")

    alpha = 2.0 / (period + 1)
    result = [values[0]]

    for value in values[1:]:
        result.append(
            alpha * value +
            (1 - alpha) * result[-1]
        )

    return result


def rsi(values, period=14):
    if len(values) < period + 1:
        raise RuntimeError("Недостаточно данных RSI")

    changes = [
        values[i] - values[i - 1]
        for i in range(1, len(values))
    ]

    gains = [max(x, 0) for x in changes]
    losses = [max(-x, 0) for x in changes]

    avg_gain = sum(gains[-period:]) / period
    avg_loss = sum(losses[-period:]) / period

    if avg_loss == 0:
        return 100.0

    if avg_gain == 0:
        return 0.0

    return 100 - 100 / (
        1 + avg_gain / avg_loss
    )


def calculate_atr(candles, period=14):
    tr = []

    for i in range(1, len(candles)):
        current = candles[i]
        previous = candles[i - 1]

        tr.append(max(
            current["high"] - current["low"],
            abs(current["high"] - previous["close"]),
            abs(current["low"] - previous["close"])
        ))

    if len(tr) < period:
        raise RuntimeError("Недостаточно данных ATR")

    return sum(tr[-period:]) / period


def calculate_macd(values):
    fast = ema(values, 12)
    slow = ema(values, 26)

    line = [
        fast[i] - slow[i]
        for i in range(len(values))
    ]

    signal = ema(line, 9)

    return line[-1], signal[-1]


def analyze_frame(candles):
    closes = [x["close"] for x in candles]

    price = closes[-1]

    e20 = ema(closes, 20)[-1]
    e50 = ema(closes, 50)[-1]
    e200 = ema(closes, 200)[-1]

    rv = rsi(closes)
    mv, ms = calculate_macd(closes)

    score = 0

    score += 1 if price > e20 else -1
    score += 1 if e20 > e50 else -1
    score += 1 if e50 > e200 else -1
    score += 1 if mv > ms else -1

    if rv > 55:
        score += 1
    elif rv < 45:
        score -= 1

    return {
        "price": price,
        "ema20": e20,
        "ema50": e50,
        "ema200": e200,
        "rsi": rv,
        "macd": mv,
        "macd_signal": ms,
        "atr": calculate_atr(candles),
        "score": score,
        "candles": candles
    }


# ==========================================================
# НОВОСТИ
# ==========================================================

def analyze_news():
    try:
        response = HTTP.get(
            NEWS_URL,
            timeout=20
        )
        response.raise_for_status()

        import xml.etree.ElementTree as ET

        root = ET.fromstring(response.content)

        items = []

        for node in root.findall(".//item")[:12]:
            title = node.findtext("title", "")

            if title:
                items.append({
                    "title": title,
                    "date": node.findtext("pubDate", ""),
                    "link": node.findtext("link", "")
                })

        up = 0
        down = 0

        for item in items:
            title = item["title"].lower()

            up += sum(
                word in title for word in NEWS_UP
            )

            down += sum(
                word in title for word in NEWS_DOWN
            )

        if up > down:
            bias = "ВОЗМОЖНО ПОДДЕРЖИВАЮТ РОСТ"
        elif down > up:
            bias = "ВОЗМОЖНО ДАВЛЕНИЕ НА ЗОЛОТО"
        else:
            bias = "СМЕШАННЫЙ ФОН"

        return {
            "items": items,
            "bias": bias,
            "error": None
        }

    except Exception as e:
        log.warning("News error: %s", e)

        return {
            "items": [],
            "bias": "НЕТ ДАННЫХ",
            "error": str(e)
        }


# ==========================================================
# ИМПУЛЬС
# ==========================================================

def detect_impulse(m5, m15):
    candles = m5["candles"]

    last = candles[-1]
    previous = candles[-2]

    recent = candles[-21:-1]

    high = max(x["high"] for x in recent)
    low = min(x["low"] for x in recent)

    movement = last["close"] - previous["close"]
    volatility = m5["atr"]

    if volatility <= 0:
        return None

    direction = None
    points = 0
    reasons = []

    if last["close"] > high:
        direction = "UP"
        points += 2
        reasons.append("Пробой локального максимума")

    elif last["close"] < low:
        direction = "DOWN"
        points += 2
        reasons.append("Пробой локального минимума")

    if abs(movement) >= volatility * 0.7:
        points += 1
        reasons.append("Ускорение движения цены")

        if direction is None:
            direction = "UP" if movement > 0 else "DOWN"

    if direction == "UP" and m15["score"] > 0:
        points += 1
        reasons.append("Подтверждение M15")

    elif direction == "DOWN" and m15["score"] < 0:
        points += 1
        reasons.append("Подтверждение M15")

    recent_ranges = [
        x["high"] - x["low"]
        for x in candles[-7:-1]
    ]

    old_ranges = [
        x["high"] - x["low"]
        for x in candles[-25:-7]
    ]

    if recent_ranges and old_ranges:
        if (
            sum(recent_ranges) / len(recent_ranges)
            < 0.8 * (
                sum(old_ranges) / len(old_ranges)
            )
        ):
            points += 1
            reasons.append("Сжатие волатильности")

    if not direction or points < 3:
        return None

    return {
        "direction": direction,
        "points": points,
        "price": last["close"],
        "reasons": reasons
    }


# ==========================================================
# АНАЛИЗ РЫНКА
# ==========================================================

def analyze_market():
    try:
        raw = get_all_market_data()

        frames = {
            name: analyze_frame(raw[name])
            for name in ["M5", "M15", "H1", "H4"]
        }

        m5 = frames["M5"]
        m15 = frames["M15"]
        h1 = frames["H1"]
        h4 = frames["H4"]

        total = (
            m5["score"]
            + 2 * m15["score"]
            + 3 * h1["score"]
            + 3 * h4["score"]
        )

        direction = "WAIT"

        if (
            total >= 28
            and m15["score"] >= 2
            and h1["score"] >= 3
            and h4["score"] >= 3
        ):
            direction = "BUY"

        elif (
            total <= -28
            and m15["score"] <= -2
            and h1["score"] <= -3
            and h4["score"] <= -3
        ):
            direction = "SELL"

        price = m5["price"]
        risk = max(
            1.5 * m15["atr"],
            0.01
        )

        sl = None
        tp1 = None
        tp2 = None
        tp3 = None

        if direction == "BUY":
            sl = price - risk
            tp1 = price + risk
            tp2 = price + risk * 2
            tp3 = price + risk * 3

        elif direction == "SELL":
            sl = price + risk
            tp1 = price - risk
            tp2 = price - risk * 2
            tp3 = price - risk * 3

        impulse = detect_impulse(m5, m15)

        return {
            "direction": direction,
            "price": price,
            "score": total,
            "sl": sl,
            "tp1": tp1,
            "tp2": tp2,
            "tp3": tp3,
            "atr": m15["atr"],
            "frames": frames,
            "impulse": impulse,
            "error": None
        }

    except Exception as e:
        log.exception("Market analysis error")

        return {
            "direction": "WAIT",
            "error": str(e)
        }


# ==========================================================
# ФОРМАТИРОВАНИЕ СИГНАЛА
# ==========================================================

def format_signal(r):
    if r.get("error"):
        return (
            f"🥇 GOLD AI PRO {VERSION}\n"
            "━━━━━━━━━━━━━━━━━━\n"
            "🟡 WAIT — ОЖИДАНИЕ\n\n"
            "❌ НЕТ СВЕЖИХ ДАННЫХ\n"
            f"Причина: {r['error']}\n\n"
            "Сигнал по старой цене запрещён."
        )

    titles = {
        "BUY": "🟢 BUY — ПОКУПКА",
        "SELL": "🔴 SELL — ПРОДАЖА",
        "WAIT": "🟡 WAIT — ОЖИДАНИЕ"
    }

    lines = [
        f"🥇 GOLD AI PRO {VERSION}",
        "━━━━━━━━━━━━━━━━━━",
        titles[r["direction"]],
        "━━━━━━━━━━━━━━━━━━",
        f"💰 Цена: {r['price']:.2f}",
        f"📊 Баллы тренда: {r['score']:+d}",
        f"📏 ATR M15: {r['atr']:.2f}",
        "━━━━━━━━━━━━━━━━━━",
        "📡 АНАЛИЗ ТАЙМФРЕЙМОВ"
    ]

    for name in ["M5", "M15", "H1", "H4"]:
        x = r["frames"][name]

        lines.append(
            f"{name}: RSI {x['rsi']:.1f} | "
            f"EMA20 {x['ema20']:.2f} | "
            f"баллы {x['score']:+d}"
        )

    if r["direction"] in ["BUY", "SELL"]:
        lines.extend([
            "━━━━━━━━━━━━━━━━━━",
            f"🎯 ENTRY: {r['price']:.2f}",
            f"🛑 STOP LOSS: {r['sl']:.2f}",
            f"✅ TP1: {r['tp1']:.2f}",
            f"✅ TP2: {r['tp2']:.2f}",
            f"🏆 TP3: {r['tp3']:.2f}"
        ])
    else:
        lines.append(
            "Подтверждения недостаточно. Ждём."
        )

    lines.extend([
        "━━━━━━━━━━━━━━━━━━",
        "📰 ФОН: оценивается отдельно",
        "📡 Источник: Twelve Data XAU/USD",
        "⚠️ Ориентировочная цена, не точная цена XAUUSD.s.",
        "⚠️ Сигнал не гарантирует прибыль."
    ])

    return "\n".join(lines)


def format_impulse(imp):
    if not imp:
        return (
            "🚀 BIG IMPULSE DETECTOR\n"
            "━━━━━━━━━━━━━━━━━━\n"
            "🟡 Сильный импульс пока не подтверждён.\n"
            "Мониторинг продолжается."
        )

    title = (
        "🚀 ВОЗМОЖЕН ИМПУЛЬС ВВЕРХ"
        if imp["direction"] == "UP"
        else "🔻 ВОЗМОЖЕН ИМПУЛЬС ВНИЗ"
    )

    return (
        "🥇 GOLD AI PRO — IMPULSE\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"{title}\n"
        f"💰 Цена: {imp['price']:.2f}\n"
        f"⚡ Сила признаков: {imp['points']}/5\n\n"
        "ПРИЧИНЫ:\n"
        + "\n".join(
            "• " + x for x in imp["reasons"]
        )
        + "\n\n⚠️ Предупреждение, не гарантия движения."
    )


def format_news(n):
    if n["error"]:
        return (
            "📰 GOLD NEWS INTELLIGENCE\n"
            "━━━━━━━━━━━━━━━━━━\n"
            "Новости временно недоступны.\n"
            + n["error"]
        )

    lines = [
        "📰 GOLD NEWS INTELLIGENCE",
        "━━━━━━━━━━━━━━━━━━",
        "ФОН: " + n["bias"],
        ""
    ]

    lines.extend(
        "• " + item["title"]
        for item in n["items"][:8]
    )

    if not n["items"]:
        lines.append("Новых заголовков не найдено.")

    lines.append(
        "\n⚠️ Заголовки не являются точным прогнозом."
    )

    return "\n".join(lines)


# ==========================================================
# СДЕЛКА — КОНТРОЛЬ SL / TP
# ==========================================================

def create_trade(r):
    if r["direction"] not in ["BUY", "SELL"]:
        return

    with STATE_LOCK:
        STATE["active_trade"] = {
            "direction": r["direction"],
            "entry": r["price"],
            "sl": r["sl"],
            "tp1": r["tp1"],
            "tp2": r["tp2"],
            "tp3": r["tp3"],
            "hit": []
        }

    save_state()


def check_trade(price):
    trade = STATE.get("active_trade")

    if not trade:
        return []

    direction = trade["direction"]

    if direction == "BUY":
        stopped = price <= trade["sl"]
        near = price <= (
            trade["sl"]
            + (trade["entry"] - trade["sl"]) * 0.2
        )

        targets = [
            ("TP1", price >= trade["tp1"]),
            ("TP2", price >= trade["tp2"]),
            ("TP3", price >= trade["tp3"])
        ]

    else:
        stopped = price >= trade["sl"]
        near = price >= (
            trade["sl"]
            - (trade["sl"] - trade["entry"]) * 0.2
        )

        targets = [
            ("TP1", price <= trade["tp1"]),
            ("TP2", price <= trade["tp2"]),
            ("TP3", price <= trade["tp3"])
        ]

    alerts = []

    if stopped:
        alerts.append(
            f"🛑 STOP LOSS достигнут. Цена: {price:.2f}"
        )

        with STATE_LOCK:
            STATE["active_trade"] = None

        save_state()
        return alerts

    if near and "STOP_WARNING" not in trade["hit"]:
        alerts.append(
            "⚠️ ВНИМАНИЕ! Цена приближается к STOP LOSS."
        )
        trade["hit"].append("STOP_WARNING")

    for label, reached in targets:
        if reached and label not in trade["hit"]:
            alerts.append(
                f"🎯 {label} достигнут. Цена: {price:.2f}"
            )
            trade["hit"].append(label)

    if "TP3" in trade["hit"]:
        alerts.append(
            "🏆 TP3 достигнут. Сценарий завершён."
        )

        with STATE_LOCK:
            STATE["active_trade"] = None

    save_state()

    return alerts


# ==========================================================
# TELEGRAM SEND
# ==========================================================

async def send(update, message):
    await update.effective_message.reply_text(
        message,
        reply_markup=KEYBOARD
    )


# ==========================================================
# КОМАНДЫ TELEGRAM
# ==========================================================

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id

    add_subscriber(chat_id)

    await send(
        update,
        f"🥇 GOLD AI PRO {VERSION}\n"
        "━━━━━━━━━━━━━━━━━━\n"
        "✅ Мониторинг рынка включён\n"
        "✅ Анализ M5 / M15 / H1 / H4\n"
        "✅ Новости включены\n"
        "✅ Детектор импульсов включён\n"
        "✅ Контроль SL / TP включён\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"Источник: {DATA_SYMBOL}\n"
        "Брокерский инструмент: XAUUSD.s\n\n"
        "Выбирай команду ниже."
    )


async def signal(update, context):
    add_subscriber(update.effective_chat.id)

    await send(update, "🔎 ПРОВЕРЯЮ РЫНОК...")

    r = await asyncio.to_thread(analyze_market)

    await send(update, format_signal(r))

    if (
        not r.get("error")
        and r["direction"] in ["BUY", "SELL"]
    ):
        create_trade(r)


async def impulse(update, context):
    add_subscriber(update.effective_chat.id)

    await send(update, "🚀 ПРОВЕРЯЮ ИМПУЛЬС...")

    r = await asyncio.to_thread(analyze_market)

    if r.get("error"):
        await send(update, format_signal(r))
    else:
        await send(update, format_impulse(r["impulse"]))


async def news(update, context):
    add_subscriber(update.effective_chat.id)

    await send(update, "📰 ЗАГРУЖАЮ НОВОСТИ...")

    n = await asyncio.to_thread(analyze_news)

    await send(update, format_news(n))


async def trade_status(update, context):
    add_subscriber(update.effective_chat.id)

    t = STATE.get("active_trade")

    if not t:
        await send(
            update,
            "🛡️ НЕТ АКТИВНОГО СЦЕНАРИЯ.\n"
            "Новый BUY или SELL запустит контроль."
        )
        return

    await send(
        update,
        "🛡️ SMART TRADE MONITOR\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"Направление: {t['direction']}\n"
        f"ENTRY: {t['entry']:.2f}\n"
        f"SL: {t['sl']:.2f}\n"
        f"TP1: {t['tp1']:.2f}\n"
        f"TP2: {t['tp2']:.2f}\n"
        f"TP3: {t['tp3']:.2f}\n"
        "Достигнуто: "
        + (", ".join(t["hit"]) or "нет")
    )


async def status(update, context):
    add_subscriber(update.effective_chat.id)

    await send(
        update,
        f"🥇 GOLD AI PRO {VERSION}\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"Источник: {DATA_SYMBOL}\n"
        "Инструмент брокера: XAUUSD.s\n"
        f"Интервал: {SCAN_SECONDS} секунд\n"
        "Таймфреймы: M5/M15/H1/H4\n"
        "Новости: Google News RSS\n"
        "Импульсы: включены\n"
        "SL / TP: включены\n"
        "Старые котировки: запрещены\n"
        "━━━━━━━━━━━━━━━━━━\n"
        "Проверка выполняется автоматически."
    )


async def text_handler(update, context):
    text = (update.message.text or "").strip()

    routes = {
        "📊 СИГНАЛ": signal,
        "🚀 ИМПУЛЬС": impulse,
        "📰 НОВОСТИ": news,
        "🛡 МОЯ СДЕЛКА": trade_status,
        "ℹ️ СТАТУС": status
    }

    handler = routes.get(text)

    if handler:
        await handler(update, context)


# ==========================================================
# АВТОМАТИЧЕСКИЙ МОНИТОРИНГ
# ==========================================================

async def auto_scan(context: ContextTypes.DEFAULT_TYPE):
    if not STATE["subscribers"]:
        return

    log.info("Starting automatic market scan")

    r = await asyncio.to_thread(analyze_market)

    if r.get("error"):
        log.warning(
            "Market data unavailable: %s",
            r["error"]
        )

        now = time.time()

        if now - STATE["last_error_notice"] > 1800:
            STATE["last_error_notice"] = now
            save_state()

            for chat_id in list(STATE["subscribers"]):
                try:
                    await context.bot.send_message(
                        chat_id=chat_id,
                        text=(
                            "⚠️ GOLD AI PRO\n"
                            "Нет свежих котировок.\n"
                            "Старый сигнал не используется.\n"
                            f"Причина: {r['error']}"
                        )
                    )
                except Exception:
                    log.exception("Error notice failed")

        return

    now = time.time()
    messages = []

    if r["direction"] in ["BUY", "SELL"]:
        if (
            STATE["last_signal"] != r["direction"]
            or now - STATE["last_signal_time"] > 3600
        ):
            messages.append(format_signal(r))

            STATE["last_signal"] = r["direction"]
            STATE["last_signal_time"] = now

            if not STATE.get("active_trade"):
                create_trade(r)

    imp = r["impulse"]

    if imp:
        key = imp["direction"]

        if (
            STATE["last_impulse"] != key
            or now - STATE["last_impulse_time"] > 1800
        ):
            messages.append(format_impulse(imp))

            STATE["last_impulse"] = key
            STATE["last_impulse_time"] = now

    messages.extend(
        check_trade(r["price"])
    )

    save_state()

    for chat_id in list(STATE["subscribers"]):
        for message in messages:
            try:
                await context.bot.send_message(
                    chat_id=chat_id,
                    text=message
                )

            except Exception:
                log.exception(
                    "Telegram automatic send failed"
                )

    log.info(
        "Scan completed: %s, price %.2f",
        r["direction"],
        r["price"]
    )


# ==========================================================
# TELEGRAM ERRORS
# ==========================================================

async def error_handler(update, context):
    log.error(
        "Telegram error",
        exc_info=context.error
    )

    error_text = str(context.error).lower()

    if "conflict" in error_text:
        log.critical(
            "409 CONFLICT: another bot instance is polling. "
            "Stop the other Render instance."
        )


# ==========================================================
# STARTUP
# ==========================================================

def main():
    if not BOT_TOKEN:
        raise RuntimeError(
            "BOT_TOKEN отсутствует в Render Environment"
        )

    if not TWELVE_KEY:
        raise RuntimeError(
            "TWELVE_DATA_API_KEY отсутствует в Environment"
        )

    log.info("====================================")
    log.info("GOLD AI PRO %s STARTING", VERSION)
    log.info("Data symbol: %s", DATA_SYMBOL)
    log.info("Broker instrument: XAUUSD.s")
    log.info("Scan interval: %s", SCAN_SECONDS)
    log.info("====================================")

    app = (
        Application.builder()
        .token(BOT_TOKEN)
        .build()
    )

    app.add_handler(
        CommandHandler("start", start)
    )

    app.add_handler(
        CommandHandler("signal", signal)
    )

    app.add_handler(
        CommandHandler("impulse", impulse)
    )

    app.add_handler(
        CommandHandler("news", news)
    )

    app.add_handler(
        CommandHandler("trade", trade_status)
    )

    app.add_handler(
        CommandHandler("status", status)
    )

    app.add_handler(
        MessageHandler(
            filters.TEXT & ~filters.COMMAND,
            text_handler
        )
    )

    app.add_error_handler(error_handler)

    app.job_queue.run_repeating(
        auto_scan,
        interval=SCAN_SECONDS,
        first=60,
        name="gold_auto_monitor"
    )

    log.info("Telegram polling starting")

    # ВАЖНО:
    # Не использовать asyncio.run() здесь.
    # run_polling самостоятельно управляет Event Loop.
    app.run_polling(
        drop_pending_updates=True,
        close_loop=True
    )


if __name__ == "__main__":
    main()
