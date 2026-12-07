
import os
import time
import json
import asyncio
import logging
import threading
import xml.etree.ElementTree as ET
from datetime import datetime, timezone

import requests

from telegram import Update, ReplyKeyboardMarkup
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    ContextTypes,
    filters
)

# =========================================================
# GOLD AI PRO 10.0 ELITE
# =========================================================

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
CHAT_ID = os.getenv("CHAT_ID", "").strip()

API_KEY = os.getenv("TWELVE_DATA_API_KEY", "").strip()

SYMBOL = os.getenv("GOLD_SYMBOL", "XAU/USD").strip()
SCAN_SECONDS = max(300, int(os.getenv("SCAN_SECONDS", "300")))
STATE_FILE = os.getenv("STATE_FILE", "/tmp/gold_state.json")

VERSION = "10.0 ELITE"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s"
)
log = logging.getLogger("GOLD_AI_PRO")

HTTP = requests.Session()
HTTP.headers.update({
    "User-Agent": "GOLD-AI-PRO/10.0",
    "Accept": "application/json"
})

# =========================================================
# TELEGRAM КНОПКИ
# =========================================================

KEYBOARD = ReplyKeyboardMarkup(
    [
        ["📊 СИГНАЛ", "🚀 ИМПУЛЬС"],
        ["📰 НОВОСТИ", "🛡️ МОЯ СДЕЛКА"],
        ["ℹ️ СТАТУС"]
    ],
    resize_keyboard=True
)

# =========================================================
# НАСТРОЙКИ РЫНКА
# =========================================================

TIMEFRAMES = {
    "M5": {
        "interval": "5min",
        "outputsize": 500,
        "max_age": 1200
    },
    "M15": {
        "interval": "15min",
        "outputsize": 500,
        "max_age": 3600
    },
    "H1": {
        "interval": "1h",
        "outputsize": 1200,
        "max_age": 14400
    }
}

NEWS_URL = (
    "https://news.google.com/rss/search?"
    "q=gold+OR+Federal+Reserve+OR+US+inflation+"
    "OR+NFP+OR+US+dollar+when:1d"
    "&hl=en-US&gl=US&ceid=US:en"
)

UP_WORDS = [
    "dollar falls",
    "dollar weakens",
    "rate cut",
    "lower rates",
    "gold rises",
    "gold gains",
    "yields fall",
    "safe haven",
    "inflation rises",
    "geopolitical tensions"
]

DOWN_WORDS = [
    "dollar rises",
    "dollar strengthens",
    "rate hike",
    "higher rates",
    "gold falls",
    "gold drops",
    "yields rise",
    "inflation falls"
]

# =========================================================
# СОСТОЯНИЕ
# =========================================================

def load_state():
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            data = {}
    except Exception:
        data = {}

    data.setdefault("subscribers", [])
    data.setdefault("active_trade", None)
    data.setdefault("last_signal", "")
    data.setdefault("last_signal_time", 0)
    data.setdefault("last_impulse", "")
    data.setdefault("last_impulse_time", 0)
    data.setdefault("last_news_hash", "")

    if CHAT_ID:
        try:
            chat_id = int(CHAT_ID)
            if chat_id not in data["subscribers"]:
                data["subscribers"].append(chat_id)
        except ValueError:
            log.warning("CHAT_ID должен быть числом")

    return data


STATE = load_state()


def save_state():
    try:
        temp = STATE_FILE + ".tmp"
        with open(temp, "w", encoding="utf-8") as f:
            json.dump(STATE, f, ensure_ascii=False)
        os.replace(temp, STATE_FILE)
    except Exception:
        log.exception("Ошибка сохранения состояния")


def add_chat(chat_id):
    if chat_id not in STATE["subscribers"]:
        STATE["subscribers"].append(chat_id)
        save_state()


# =========================================================
# КЭШ КОТИРОВОК
# =========================================================

MARKET_CACHE = {}
CACHE_LOCK = threading.Lock()
CACHE_SECONDS = 90


def fetch_candles(name, cfg):
    if not API_KEY:
        raise RuntimeError(
            "Нет TWELVE_DATA_API_KEY в Render Environment"
        )

    interval = cfg["interval"]

    with CACHE_LOCK:
        cached = MARKET_CACHE.get(interval)

        if cached and time.time() - cached["time"] < CACHE_SECONDS:
            return cached["candles"]

    url = "https://api.twelvedata.com/time_series"

    response = HTTP.get(
        url,
        params={
            "symbol": SYMBOL,
            "interval": interval,
            "outputsize": cfg["outputsize"],
            "apikey": API_KEY,
            "timezone": "UTC",
            "format": "JSON"
        },
        timeout=25
    )

    response.raise_for_status()
    payload = response.json()

    if payload.get("status") == "error" or payload.get("code"):
        raise RuntimeError(
            "Twelve Data: " +
            str(payload.get("message", payload))
        )

    values = payload.get("values")

    if not values:
        raise RuntimeError(
            "Провайдер не вернул свечи: " + str(payload)
        )

    candles = []

    for item in reversed(values):
        try:
            dt = datetime.strptime(
                item["datetime"],
                "%Y-%m-%d %H:%M:%S"
            ).replace(tzinfo=timezone.utc)

            candles.append({
                "time": int(dt.timestamp()),
                "open": float(item["open"]),
                "high": float(item["high"]),
                "low": float(item["low"]),
                "close": float(item["close"]),
                "volume": float(item.get("volume") or 0)
            })

        except (KeyError, TypeError, ValueError):
            continue

    if len(candles) < 210:
        raise RuntimeError(
            f"{name}: получено только {len(candles)} свечей"
        )

    if candles[-1]["time"] <= candles[-2]["time"]:
        raise RuntimeError("Время свечей некорректно")

    with CACHE_LOCK:
        MARKET_CACHE[interval] = {
            "time": time.time(),
            "candles": candles
        }

    log.info(
        "Котировки получены: %s %s, свечей: %s",
        SYMBOL, name, len(candles)
    )

    return candles


def get_market():
    result = {}

    for name, cfg in TIMEFRAMES.items():
        candles = fetch_candles(name, cfg)

        age = time.time() - candles[-1]["time"]

        if age < -120:
            raise RuntimeError(
                f"{name}: время последней свечи из будущего"
            )

        if age > cfg["max_age"]:
            raise RuntimeError(
                f"{name}: устаревшие данные "
                f"({age / 60:.1f} минут)"
            )

        result[name] = candles

    return result


# =========================================================
# ИНДИКАТОРЫ
# =========================================================

def ema(values, period):
    if not values:
        raise RuntimeError("Нет данных EMA")

    alpha = 2.0 / (period + 1)
    output = [values[0]]

    for value in values[1:]:
        output.append(
            alpha * value + (1 - alpha) * output[-1]
        )

    return output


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

    return 100 - 100 / (1 + avg_gain / avg_loss)


def atr(candles, period=14):
    values = []

    for i in range(1, len(candles)):
        current = candles[i]
        previous = candles[i - 1]

        values.append(max(
            current["high"] - current["low"],
            abs(current["high"] - previous["close"]),
            abs(current["low"] - previous["close"])
        ))

    if len(values) < period:
        raise RuntimeError("Недостаточно данных ATR")

    return sum(values[-period:]) / period


def macd(values):
    fast = ema(values, 12)
    slow = ema(values, 26)

    line = [
        fast[i] - slow[i]
        for i in range(len(values))
    ]

    signal = ema(line, 9)

    return line[-1], signal[-1]


def analyze_frame(candles):
    # Используем только закрытые свечи.
    closed = candles[:-1]

    if len(closed) < 200:
        raise RuntimeError("Мало закрытых свечей")

    closes = [x["close"] for x in closed]

    price = closes[-1]
    e20 = ema(closes, 20)[-1]
    e50 = ema(closes, 50)[-1]
    e200 = ema(closes, 200)[-1]

    rv = rsi(closes)
    mv, ms = macd(closes)
    av = atr(closed)

    score = 0

    score += 1 if price > e20 else -1
    score += 1 if e20 > e50 else -1
    score += 1 if e50 > e200 else -1
    score += 1 if mv > ms else -1
    score += 1 if rv > 55 else (-1 if rv < 45 else 0)

    return {
        "price": price,
        "ema20": e20,
        "ema50": e50,
        "ema200": e200,
        "rsi": rv,
        "macd": mv,
        "macd_signal": ms,
        "atr": av,
        "score": score,
        "candles": closed
    }


# =========================================================
# СОЗДАНИЕ H4 ИЗ H1
# =========================================================

def aggregate_h4(h1):
    buckets = {}

    for c in h1:
        key = (c["time"] // 14400) * 14400

        if key not in buckets:
            buckets[key] = {
                "time": key,
                "open": c["open"],
                "high": c["high"],
                "low": c["low"],
                "close": c["close"],
                "volume": c["volume"]
            }
        else:
            b = buckets[key]
            b["high"] = max(b["high"], c["high"])
            b["low"] = min(b["low"], c["low"])
            b["close"] = c["close"]
            b["volume"] += c["volume"]

    current = (int(time.time()) // 14400) * 14400

    return [
        buckets[k]
        for k in sorted(buckets)
        if k < current
    ]


# =========================================================
# АНАЛИЗ НОВОСТЕЙ
# =========================================================

def analyze_news():
    try:
        response = HTTP.get(NEWS_URL, timeout=20)
        response.raise_for_status()

        root = ET.fromstring(response.content)
        items = []

        for node in root.findall(".//item")[:15]:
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

            up += sum(word in title for word in UP_WORDS)
            down += sum(word in title for word in DOWN_WORDS)

        if up > down:
            bias = "ПОТЕНЦИАЛЬНО ВВЕРХ"
        elif down > up:
            bias = "ПОТЕНЦИАЛЬНО ВНИЗ"
        else:
            bias = "НЕЙТРАЛЬНО / СМЕШАННО"

        return {
            "items": items,
            "bias": bias,
            "error": None
        }

    except Exception as e:
        log.warning("Новости недоступны: %s", e)

        return {
            "items": [],
            "bias": "НЕТ ДАННЫХ",
            "error": str(e)
        }


# =========================================================
# ДЕТЕКТОР ВОЗМОЖНОГО ИМПУЛЬСА
# =========================================================

def detect_impulse(m5, m15):
    candles = m5["candles"]

    if len(candles) < 30:
        return None

    last = candles[-1]
    previous = candles[-2]

    recent_high = max(
        x["high"] for x in candles[-21:-1]
    )

    recent_low = min(
        x["low"] for x in candles[-21:-1]
    )

    movement = last["close"] - previous["close"]
    volatility = m5["atr"]

    if volatility <= 0:
        return None

    direction = None
    points = 0
    reasons = []

    if last["close"] > recent_high:
        direction = "UP"
        points += 2
        reasons.append("Пробой локального максимума")

    elif last["close"] < recent_low:
        direction = "DOWN"
        points += 2
        reasons.append("Пробой локального минимума")

    if abs(movement) >= volatility * 0.7:
        points += 1
        reasons.append("Ускорение цены")

        if direction is None:
            direction = "UP" if movement > 0 else "DOWN"

    recent_ranges = [
        x["high"] - x["low"]
        for x in candles[-7:-1]
    ]

    old_ranges = [
        x["high"] - x["low"]
        for x in candles[-25:-7]
    ]

    if recent_ranges and old_ranges:
        recent_avg = sum(recent_ranges) / len(recent_ranges)
        old_avg = sum(old_ranges) / len(old_ranges)

        if old_avg > 0 and recent_avg < old_avg * 0.8:
            points += 1
            reasons.append("Сжатие волатильности")

    if direction == "UP" and m15["score"] > 0:
        points += 1
        reasons.append("Поддержка M15")

    if direction == "DOWN" and m15["score"] < 0:
        points += 1
        reasons.append("Поддержка M15")

    if not direction or points < 3:
        return None

    return {
        "direction": direction,
        "points": points,
        "price": last["close"],
        "reasons": reasons
    }


# =========================================================
# ГЛАВНЫЙ АНАЛИЗ
# =========================================================

def analyze_market():
    try:
        raw = get_market()

        h4_candles = aggregate_h4(raw["H1"])

        if len(h4_candles) < 200:
            raise RuntimeError(
                "Недостаточно истории для анализа H4. "
                "Нужно больше часовых свечей."
            )

        frames = {
            "M5": analyze_frame(raw["M5"]),
            "M15": analyze_frame(raw["M15"]),
            "H1": analyze_frame(raw["H1"]),
            "H4": analyze_frame(h4_candles)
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
            total >= 18
            and m15["score"] >= 2
            and h1["score"] >= 3
            and h4["score"] >= 3
        ):
            direction = "BUY"

        elif (
            total <= -18
            and m15["score"] <= -2
            and h1["score"] <= -3
            and h4["score"] <= -3
        ):
            direction = "SELL"

        price = m5["price"]
        risk = 1.5 * m15["atr"]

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
            "impulse": detect_impulse(m5, m15),
            "news": analyze_news(),
            "error": None
        }

    except Exception as e:
        log.exception("Ошибка анализа")

        return {
            "direction": "WAIT",
            "error": str(e)
        }


# =========================================================
# ФОРМАТ СИГНАЛА
# =========================================================

def format_signal(r):
    if r.get("error"):
        return (
            "🟡 GOLD AI PRO 10.0 — WAIT\n"
            "━━━━━━━━━━━━━━━━━━\n"
            "❌ НЕТ СВЕЖИХ НАДЁЖНЫХ ДАННЫХ\n\n"
            f"Причина: {r['error']}\n\n"
            "Сигнал по старой цене запрещён."
        )

    titles = {
        "BUY": "🟢 BUY — ПОКУПКА",
        "SELL": "🔴 SELL — ПРОДАЖА",
        "WAIT": "🟡 WAIT — ОЖИДАНИЕ"
    }

    lines = [
        "🥇 GOLD AI PRO 10.0 ELITE",
        "━━━━━━━━━━━━━━━━━━",
        titles[r["direction"]],
        f"💰 Цена XAU/USD: {r['price']:.2f}",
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
            f"Баллы {x['score']:+d}"
        )

    if r["direction"] in ["BUY", "SELL"]:
        lines += [
            "━━━━━━━━━━━━━━━━━━",
            f"🎯 ENTRY: {r['price']:.2f}",
            f"🛑 STOP LOSS: {r['sl']:.2f}",
            f"🥇 TP1: {r['tp1']:.2f}",
            f"🥈 TP2: {r['tp2']:.2f}",
            f"🥉 TP3: {r['tp3']:.2f}"
        ]
    else:
        lines.append(
            "Подтверждения недостаточно. Ждём."
        )

    lines += [
        "━━━━━━━━━━━━━━━━━━",
        f"📰 НОВОСТНОЙ ФОН: {r['news']['bias']}",
        f"📡 Источник: Twelve Data ({SYMBOL})",
        "⚠️ Цена может отличаться от XAUUSD.s у брокера."
    ]

    return "\n".join(lines)


# =========================================================
# ФОРМАТ ИМПУЛЬСА
# =========================================================

def format_impulse(imp):
    if not imp:
        return (
            "🟡 GOLD AI PRO — BIG IMPULSE\n"
            "━━━━━━━━━━━━━━━━━━\n"
            "Пока нет достаточных признаков сильного движения.\n\n"
            "Мониторинг продолжается.\n"
            "Ожидаем пробой и подтверждение."
        )

    title = (
        "🚀 ВОЗМОЖЕН ИМПУЛЬС ВВЕРХ"
        if imp["direction"] == "UP"
        else "🔻 ВОЗМОЖЕН ИМПУЛЬС ВНИЗ"
    )

    return (
        "🥇 GOLD AI PRO 10.0\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"{title}\n"
        f"💰 Цена: {imp['price']:.2f}\n"
        f"⚡ Сила признаков: {imp['points']}/5\n\n"
        "ПРИЧИНЫ:\n"
        + "\n".join("• " + x for x in imp["reasons"])
        + "\n\n⚠️ Возможный импульс, не гарантия движения."
    )


# =========================================================
# ФОРМАТ НОВОСТЕЙ
# =========================================================

def format_news(n):
    if n["error"]:
        return (
            "📰 GOLD NEWS INTELLIGENCE\n"
            "━━━━━━━━━━━━━━━━━━\n"
            "Новости временно недоступны:\n"
            + n["error"]
        )

    lines = [
        "📰 GOLD NEWS INTELLIGENCE",
        "━━━━━━━━━━━━━━━━━━",
        "Оценка заголовков: " + n["bias"],
        ""
    ]

    if not n["items"]:
        lines.append("Новых заголовков не найдено.")

    for item in n["items"][:8]:
        lines.append("• " + item["title"])

    lines.append(
        "\n⚠️ Заголовки не гарантируют направление рынка."
    )

    return "\n".join(lines)


# =========================================================
# СОЗДАНИЕ СДЕЛКИ
# =========================================================

def create_trade(r):
    if r["direction"] not in ["BUY", "SELL"]:
        return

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


# =========================================================
# КОНТРОЛЬ SL / TP
# =========================================================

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
        STATE["active_trade"] = None
        save_state()
        return alerts

    if near and "STOP_WARNING" not in trade["hit"]:
        alerts.append(
            "⚠️ ВНИМАНИЕ: цена приближается к STOP LOSS."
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
        STATE["active_trade"] = None

    save_state()
    return alerts


# =========================================================
# TELEGRAM ОБЩИЕ ФУНКЦИИ
# =========================================================

async def send(update, message):
    await update.effective_message.reply_text(
        message,
        reply_markup=KEYBOARD
    )


async def start(update, context):
    add_chat(update.effective_chat.id)

    await send(
        update,
        "🥇 GOLD AI PRO 10.0 ELITE\n"
        "━━━━━━━━━━━━━━━━━━\n"
        "✅ Мониторинг рынка\n"
        "✅ Анализ новостей\n"
        "✅ Детектор импульсов\n"
        "✅ Контроль SL / TP\n"
        "✅ M5 / M15 / H1 / H4\n"
        f"✅ Источник: Twelve Data {SYMBOL}\n\n"
        "Выбери нужную команду."
    )


# =========================================================
# КНОПКА СИГНАЛ
# =========================================================

async def signal(update, context):
    add_chat(update.effective_chat.id)

    await send(update, "🔎 ПРОВЕРЯЮ РЫНОК...")

    r = await asyncio.to_thread(analyze_market)

    await send(update, format_signal(r))

    if (
        not r.get("error")
        and r["direction"] in ["BUY", "SELL"]
    ):
        create_trade(r)


# =========================================================
# КНОПКА ИМПУЛЬС
# =========================================================

async def impulse(update, context):
    add_chat(update.effective_chat.id)

    await send(update, "🚀 ПРОВЕРЯЮ ВОЗМОЖНЫЙ ИМПУЛЬС...")

    r = await asyncio.to_thread(analyze_market)

    if r.get("error"):
        await send(update, format_signal(r))
    else:
        await send(update, format_impulse(r["impulse"]))


# =========================================================
# КНОПКА НОВОСТИ
# =========================================================

async def news(update, context):
    add_chat(update.effective_chat.id)

    await send(update, "📰 АНАЛИЗИРУЮ НОВОСТИ...")

    n = await asyncio.to_thread(analyze_news)

    await send(update, format_news(n))


# =========================================================
# МОЯ СДЕЛКА
# =========================================================

async def trade_status(update, context):
    add_chat(update.effective_chat.id)

    t = STATE.get("active_trade")

    if not t:
        await send(
            update,
            "🛡️ Нет активного сценария для контроля."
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


# =========================================================
# СТАТУС
# =========================================================

async def status(update, context):
    add_chat(update.effective_chat.id)

    await send(
        update,
        "🥇 GOLD AI PRO 10.0\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"Символ: {SYMBOL}\n"
        f"Автопроверка: {SCAN_SECONDS} сек.\n"
        "Таймфреймы: M5/M15/H1/H4\n"
        "Источник: Twelve Data\n"
        "Новости: Google News RSS\n"
        "Импульсы: включены\n"
        "Контроль SL/TP: включён\n"
        f"Подписчиков: {len(STATE['subscribers'])}\n"
        "Мониторинг: активен"
    )


# =========================================================
# ОБРАБОТКА КНОПОК
# =========================================================

async def text_handler(update, context):
    text = (update.message.text or "").strip()

    routes = {
        "📊 СИГНАЛ": signal,
        "🚀 ИМПУЛЬС": impulse,
        "📰 НОВОСТИ": news,
        "🛡️ МОЯ СДЕЛКА": trade_status,
        "ℹ️ СТАТУС": status
    }

    handler = routes.get(text)

    if handler:
        await handler(update, context)


# =========================================================
# АВТОМАТИЧЕСКИЙ МОНИТОРИНГ
# =========================================================

async def auto_scan(context):
    if not STATE["subscribers"]:
        return

    log.info("Начало автоматического анализа")

    r = await asyncio.to_thread(analyze_market)

    if r.get("error"):
        log.warning(
            "Нет свежих данных: %s",
            r["error"]
        )
        return

    now = time.time()
    messages = []

    # Автоматические торговые сигналы.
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

    # Автоматические предупреждения об импульсе.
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

    # Проверка открытой сделки.
    messages.extend(check_trade(r["price"]))

    save_state()

    for chat_id in list(STATE["subscribers"]):
        for message in messages:
            try:
                await context.bot.send_message(
                    chat_id=chat_id,
                    text=message,
                    reply_markup=KEYBOARD
                )
            except Exception:
                log.exception(
                    "Ошибка отправки сообщения в %s",
                    chat_id
                )

    log.info(
        "Анализ завершён: цена=%.2f направление=%s",
        r["price"],
        r["direction"]
    )


# =========================================================
# ОБРАБОТЧИК ОШИБОК
# =========================================================

async def error_handler(update, context):
    log.error(
        "Telegram error",
        exc_info=context.error
    )

    if update and update.effective_message:
        try:
            await update.effective_message.reply_text(
                "⚠️ Ошибка обработки. Проверь Logs Render."
            )
        except Exception:
            pass


# =========================================================
# ЗАПУСК БОТА
# =========================================================

def main():
    if not BOT_TOKEN:
        raise RuntimeError(
            "Добавь BOT_TOKEN в Render Environment"
        )

    if not API_KEY:
        raise RuntimeError(
            "Добавь TWELVE_DATA_API_KEY в Render Environment"
        )

    log.info("====================================")
    log.info("GOLD AI PRO %s STARTING", VERSION)
    log.info("Symbol: %s", SYMBOL)
    log.info("Scan interval: %s", SCAN_SECONDS)
    log.info("Subscribers: %s", len(STATE["subscribers"]))
    log.info("====================================")

    app = Application.builder().token(BOT_TOKEN).build()

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("signal", signal))
    app.add_handler(CommandHandler("impulse", impulse))
    app.add_handler(CommandHandler("news", news))
    app.add_handler(CommandHandler("trade", trade_status))
    app.add_handler(CommandHandler("status", status))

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
        name="gold_monitor"
    )

    log.info("Telegram bot is ready")
    log.info("Automatic market monitoring scheduled")

    # Важно для совместимости с Python 3.14.
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)

    try:
        app.run_polling(
            drop_pending_updates=True,
            close_loop=False
        )
    finally:
        if not loop.is_closed():
            loop.close()


if __name__ == "__main__":
    main()
