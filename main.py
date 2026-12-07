
import os
import json
import time
import asyncio
import logging
import requests
import xml.etree.ElementTree as ET

from datetime import datetime, timezone
from telegram import Update, ReplyKeyboardMarkup
from telegram.ext import (
    Application, CommandHandler, MessageHandler,
    ContextTypes, filters
)

# =====================================================
# GOLD AI PRO 9.0 ULTIMATE ELITE
# =====================================================

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()

# Yahoo Finance spot gold reference.
# This is NOT a guaranteed exact match for broker XAUUSD.s.
SYMBOL = "XAUUSD=X"

SCAN_SECONDS = int(os.getenv("SCAN_SECONDS", "300"))
STATE_FILE = os.getenv("STATE_FILE", "gold_state.json")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s"
)
log = logging.getLogger("GOLD_AI_PRO")

SESSION = requests.Session()
SESSION.headers.update({
    "User-Agent": "Mozilla/5.0"
})

KEYBOARD = ReplyKeyboardMarkup(
    [
        ["📊 СИГНАЛ", "🚀 ИМПУЛЬС"],
        ["📰 НОВОСТИ", "🛡️ МОЯ СДЕЛКА"],
        ["ℹ️ СТАТУС"]
    ],
    resize_keyboard=True
)

TIMEFRAMES = {
    "M5": {
        "interval": "5m",
        "range": "5d",
        "max_age": 20 * 60
    },
    "M15": {
        "interval": "15m",
        "range": "1mo",
        "max_age": 40 * 60
    },
    "H1": {
        "interval": "60m",
        "range": "3mo",
        "max_age": 120 * 60
    }
}

# =====================================================
# PERSISTENT STATE
# =====================================================

def load_state():
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {
            "subscribers": [],
            "active_trade": None,
            "last_signal": "",
            "last_signal_time": 0,
            "last_impulse": "",
            "last_impulse_time": 0,
            "last_news": []
        }


STATE = load_state()


def save_state():
    try:
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(STATE, f, ensure_ascii=False, indent=2)
    except Exception:
        log.exception("State save error")


# =====================================================
# MARKET DATA
# =====================================================

def get_candles(interval, period):
    url = (
        "https://query1.finance.yahoo.com/"
        "v8/finance/chart/XAUUSD%3DX"
    )

    response = SESSION.get(
        url,
        params={
            "interval": interval,
            "range": period,
            "events": "history"
        },
        timeout=20
    )

    response.raise_for_status()
    payload = response.json()

    result = payload.get("chart", {}).get("result")

    if not result:
        raise RuntimeError(
            "Yahoo не вернул котировки: " +
            str(payload.get("chart", {}).get("error"))
        )

    item = result[0]
    timestamps = item.get("timestamp", [])
    quote = item["indicators"]["quote"][0]

    closes = quote.get("close", [])
    highs = quote.get("high", [])
    lows = quote.get("low", [])
    volumes = quote.get("volume", [])

    candles = []

    for i, timestamp in enumerate(timestamps):
        if i >= len(closes):
            continue

        if (
            closes[i] is None
            or highs[i] is None
            or lows[i] is None
        ):
            continue

        candles.append({
            "time": int(timestamp),
            "open": float(
                quote.get("open", [None] * len(closes))[i]
                or closes[i]
            ),
            "close": float(closes[i]),
            "high": float(highs[i]),
            "low": float(lows[i]),
            "volume": (
                float(volumes[i])
                if i < len(volumes) and volumes[i] is not None
                else 0
            )
        })

    if len(candles) < 210:
        raise RuntimeError(
            f"Мало свечей: получено {len(candles)}"
        )

    return candles


def get_market():
    data = {}

    for name, settings in TIMEFRAMES.items():
        candles = get_candles(
            settings["interval"],
            settings["range"]
        )

        last = candles[-1]
        age = time.time() - last["time"]

        if age < -120:
            raise RuntimeError(
                f"{name}: неправильное время котировки"
            )

        if age > settings["max_age"]:
            raise RuntimeError(
                f"{name}: устаревшая свеча "
                f"({age / 60:.1f} минут)"
            )

        data[name] = {
            "candles": candles,
            "age": age
        }

    # H4 is built from H1 candles.
    data["H4"] = {
        "candles": aggregate_h4(data["H1"]["candles"]),
        "age": data["H1"]["age"]
    }

    if len(data["H4"]["candles"]) < 50:
        raise RuntimeError("Недостаточно данных H4")

    return data


def aggregate_h4(candles):
    groups = {}

    for c in candles:
        bucket = (c["time"] // 14400) * 14400

        if bucket not in groups:
            groups[bucket] = {
                "time": bucket,
                "open": c["open"],
                "high": c["high"],
                "low": c["low"],
                "close": c["close"],
                "volume": c["volume"]
            }
        else:
            g = groups[bucket]
            g["high"] = max(g["high"], c["high"])
            g["low"] = min(g["low"], c["low"])
            g["close"] = c["close"]
            g["volume"] += c["volume"]

    now_bucket = (int(time.time()) // 14400) * 14400

    # Exclude the still-forming H4 candle.
    return [
        groups[k] for k in sorted(groups)
        if k < now_bucket
    ]


# =====================================================
# TECHNICAL INDICATORS
# =====================================================

def ema(values, period):
    alpha = 2 / (period + 1)
    result = [values[0]]

    for value in values[1:]:
        result.append(
            alpha * value + (1 - alpha) * result[-1]
        )

    return result


def calculate_rsi(values, period=14):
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

    rs = avg_gain / avg_loss
    return 100 - 100 / (1 + rs)


def calculate_atr(candles, period=14):
    tr_values = []

    for i in range(1, len(candles)):
        c = candles[i]
        prev = candles[i - 1]

        tr = max(
            c["high"] - c["low"],
            abs(c["high"] - prev["close"]),
            abs(c["low"] - prev["close"])
        )

        tr_values.append(tr)

    return sum(tr_values[-period:]) / period


def calculate_macd(values):
    fast = ema(values, 12)
    slow = ema(values, 26)

    line = [
        fast[i] - slow[i]
        for i in range(len(values))
    ]

    signal = ema(line, 9)

    return line[-1], signal[-1]


def analyze_timeframe(candles):
    # Use closed candles, not the forming candle.
    candles = candles[:-1]
    closes = [c["close"] for c in candles]

    price = closes[-1]

    e20 = ema(closes, 20)[-1]
    e50 = ema(closes, 50)[-1]
    e200 = ema(closes, 200)[-1]

    rsi = calculate_rsi(closes)
    macd, macd_signal = calculate_macd(closes)
    atr = calculate_atr(candles)

    score = 0

    if price > e20:
        score += 1
    else:
        score -= 1

    if e20 > e50:
        score += 1
    else:
        score -= 1

    if e50 > e200:
        score += 1
    else:
        score -= 1

    if macd > macd_signal:
        score += 1
    else:
        score -= 1

    if rsi > 55:
        score += 1
    elif rsi < 45:
        score -= 1

    return {
        "price": price,
        "ema20": e20,
        "ema50": e50,
        "ema200": e200,
        "rsi": rsi,
        "macd": macd,
        "macd_signal": macd_signal,
        "atr": atr,
        "score": score,
        "candles": candles
    }


# =====================================================
# NEWS INTELLIGENCE
# =====================================================

NEWS_URL = (
    "https://news.google.com/rss/search?"
    "q=gold+OR+Federal+Reserve+OR+US+inflation+"
    "OR+NFP+when:1d&hl=en-US&gl=US&ceid=US:en"
)

UP_WORDS = [
    "dollar falls", "dollar weakens", "rate cut",
    "lower rates", "gold rises", "gold gains",
    "inflation slows", "safe haven demand"
]

DOWN_WORDS = [
    "dollar rises", "dollar strengthens",
    "rate hike", "higher rates", "gold falls",
    "gold drops", "yields rise"
]


def get_news():
    response = SESSION.get(NEWS_URL, timeout=20)
    response.raise_for_status()

    root = ET.fromstring(response.content)
    items = root.findall(".//item")

    news = []

    for item in items[:12]:
        title = item.findtext("title", "")
        link = item.findtext("link", "")
        date = item.findtext("pubDate", "")

        if title:
            news.append({
                "title": title,
                "link": link,
                "date": date
            })

    return news


def analyze_news():
    try:
        news = get_news()

        up = 0
        down = 0

        for item in news:
            title = item["title"].lower()

            up += sum(word in title for word in UP_WORDS)
            down += sum(word in title for word in DOWN_WORDS)

        if up > down:
            bias = "ПОТЕНЦИАЛЬНО ВВЕРХ"
        elif down > up:
            bias = "ПОТЕНЦИАЛЬНО ВНИЗ"
        else:
            bias = "СМЕШАННО / НЕЙТРАЛЬНО"

        return {
            "news": news,
            "up": up,
            "down": down,
            "bias": bias,
            "error": None
        }

    except Exception as e:
        return {
            "news": [],
            "up": 0,
            "down": 0,
            "bias": "НЕТ ДАННЫХ",
            "error": str(e)
        }


# =====================================================
# IMPULSE DETECTOR
# =====================================================

def detect_impulse(m5, m15):
    candles = m5["candles"]

    if len(candles) < 30:
        return None

    closes = [c["close"] for c in candles]
    last = candles[-1]

    atr = m5["atr"]

    if atr <= 0:
        return None

    previous = candles[-2]

    recent_high = max(
        c["high"] for c in candles[-21:-1]
    )
    recent_low = min(
        c["low"] for c in candles[-21:-1]
    )

    movement = last["close"] - previous["close"]

    # Range compression before possible expansion.
    recent_ranges = [
        c["high"] - c["low"]
        for c in candles[-7:-1]
    ]

    older_ranges = [
        c["high"] - c["low"]
        for c in candles[-25:-7]
    ]

    compression = (
        sum(recent_ranges) / len(recent_ranges)
        < sum(older_ranges) / len(older_ranges) * 0.8
    )

    direction = None
    strength = 0
    reason = []

    if last["close"] > recent_high:
        direction = "UP"
        strength += 2
        reason.append("пробой локального максимума")

    elif last["close"] < recent_low:
        direction = "DOWN"
        strength += 2
        reason.append("пробой локального минимума")

    if abs(movement) > atr * 0.7:
        strength += 1
        reason.append("ускорение цены")

        if movement > 0:
            direction = direction or "UP"
        else:
            direction = direction or "DOWN"

    if compression:
        strength += 1
        reason.append("сжатие волатильности")

    if direction == "UP" and m15["score"] > 0:
        strength += 1

    if direction == "DOWN" and m15["score"] < 0:
        strength += 1

    if not direction or strength < 3:
        return None

    return {
        "direction": direction,
        "strength": strength,
        "reason": reason,
        "price": last["close"]
    }


# =====================================================
# SIGNAL ENGINE
# =====================================================

def analyze_market():
    try:
        market = get_market()

        results = {
            name: analyze_timeframe(item["candles"])
            for name, item in market.items()
        }

        m5 = results["M5"]
        m15 = results["M15"]
        h1 = results["H1"]
        h4 = results["H4"]

        # Higher timeframes have greater weight.
        total = (
            m5["score"]
            + m15["score"] * 2
            + h1["score"] * 3
            + h4["score"] * 3
        )

        direction = "WAIT"

        if (
            total >= 18
            and h1["score"] >= 3
            and h4["score"] >= 3
            and m15["score"] >= 2
        ):
            direction = "BUY"

        elif (
            total <= -18
            and h1["score"] <= -3
            and h4["score"] <= -3
            and m15["score"] <= -2
        ):
            direction = "SELL"

        price = m5["price"]
        atr = m15["atr"]

        sl = tp1 = tp2 = tp3 = None

        if direction == "BUY":
            sl = price - atr * 1.5
            risk = price - sl
            tp1 = price + risk
            tp2 = price + risk * 2
            tp3 = price + risk * 3

        elif direction == "SELL":
            sl = price + atr * 1.5
            risk = sl - price
            tp1 = price - risk
            tp2 = price - risk * 2
            tp3 = price - risk * 3

        impulse = detect_impulse(m5, m15)

        news = analyze_news()

        return {
            "direction": direction,
            "price": price,
            "score": total,
            "sl": sl,
            "tp1": tp1,
            "tp2": tp2,
            "tp3": tp3,
            "atr": atr,
            "results": results,
            "impulse": impulse,
            "news": news,
            "market": market,
            "error": None
        }

    except Exception as e:
        log.exception("Analysis failed")
        return {
            "direction": "WAIT",
            "error": str(e)
        }


# =====================================================
# FORMATTING
# =====================================================

def format_signal(r):
    if r.get("error"):
        return (
            "🟡 GOLD AI PRO 9.0 — WAIT\n"
            "━━━━━━━━━━━━━━━━━━\n"
            "❌ НЕТ СВЕЖИХ ДАННЫХ\n\n"
            f"Причина: {r['error']}\n\n"
            "Старые котировки не используются."
        )

    direction = r["direction"]

    title = {
        "BUY": "🟢 BUY — ПОКУПКА",
        "SELL": "🔴 SELL — ПРОДАЖА",
        "WAIT": "🟡 WAIT — ОЖИДАНИЕ"
    }[direction]

    lines = [
        "🥇 GOLD AI PRO 9.0",
        "━━━━━━━━━━━━━━━━━━",
        title,
        "━━━━━━━━━━━━━━━━━━",
        f"💰 Цена: {r['price']:.2f}",
        f"📊 Баллы тренда: {r['score']:+d}",
        f"📏 ATR M15: {r['atr']:.2f}",
        "━━━━━━━━━━━━━━━━━━",
        "📡 АНАЛИЗ РЫНКА"
    ]

    for name in ["M5", "M15", "H1", "H4"]:
        x = r["results"][name]

        lines.append(
            f"{name}: RSI {x['rsi']:.1f} | "
            f"EMA20 {x['ema20']:.2f} | "
            f"Score {x['score']:+d}"
        )

    if direction != "WAIT":
        lines.extend([
            "━━━━━━━━━━━━━━━━━━",
            "🎯 ТОРГОВЫЙ ПЛАН",
            f"ENTRY: {r['price']:.2f}",
            f"STOP LOSS: {r['sl']:.2f}",
            f"TP1: {r['tp1']:.2f}",
            f"TP2: {r['tp2']:.2f}",
            f"TP3: {r['tp3']:.2f}"
        ])
    else:
        lines.append(
            "Нет достаточного подтверждения. "
            "Ожидаем более сильный сигнал."
        )

    lines.extend([
        "━━━━━━━━━━━━━━━━━━",
        f"📰 NEWS BIAS: {r['news']['bias']}",
        "⚠️ Новости оцениваются по заголовкам, "
        "это не гарантированный прогноз.",
        "⚠️ Источник цены: Yahoo XAUUSD=X.",
        "Это не точная котировка брокера XAUUSD.s."
    ])

    return "\n".join(lines)


def format_impulse(impulse):
    if not impulse:
        return (
            "🟡 BIG IMPULSE DETECTOR\n"
            "━━━━━━━━━━━━━━━━━━\n"
            "Пока нет достаточных признаков "
            "сильного движения.\n"
            "Наблюдение продолжается."
        )

    if impulse["direction"] == "UP":
        title = "🚀 СКОРО ВОЗМОЖЕН ИМПУЛЬС ВВЕРХ"
    else:
        title = "🔻 СКОРО ВОЗМОЖЕН ИМПУЛЬС ВНИЗ"

    return (
        "🥇 GOLD AI PRO 9.0\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"{title}\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"💰 Цена: {impulse['price']:.2f}\n"
        f"⚡ Баллы признаков: {impulse['strength']}/5\n"
        "📌 Причины:\n"
        + "\n".join("• " + x for x in impulse["reason"])
        + "\n\n⚠️ Это раннее предупреждение, "
        "а не гарантия импульса."
    )


# =====================================================
# TRADE MONITOR
# =====================================================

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
        "hit": [],
        "created": time.time()
    }

    save_state()


def check_trade(price):
    trade = STATE.get("active_trade")

    if not trade:
        return []

    direction = trade["direction"]
    alerts = []

    if direction == "BUY":
        stop_hit = price <= trade["sl"]
        targets = [
            ("TP1", price >= trade["tp1"]),
            ("TP2", price >= trade["tp2"]),
            ("TP3", price >= trade["tp3"])
        ]
        near_stop = (
            price <= trade["sl"] + (trade["entry"] - trade["sl"]) * 0.2
        )

    else:
        stop_hit = price >= trade["sl"]
        targets = [
            ("TP1", price <= trade["tp1"]),
            ("TP2", price <= trade["tp2"]),
            ("TP3", price <= trade["tp3"])
        ]
        near_stop = (
            price >= trade["sl"] - (trade["sl"] - trade["entry"]) * 0.2
        )

    if stop_hit:
        alerts.append(
            "🛑 STOP LOSS ДОСТИГНУТ\n"
            f"Цена: {price:.2f}"
        )
        STATE["active_trade"] = None
        save_state()
        return alerts

    if near_stop and "STOP_WARNING" not in trade["hit"]:
        alerts.append(
            "⚠️ ВНИМАНИЕ! Цена приближается к STOP LOSS."
        )
        trade["hit"].append("STOP_WARNING")

    for name, reached in targets:
        if reached and name not in trade["hit"]:
            alerts.append(
                f"🎯 {name} ДОСТИГНУТ\n"
                f"Цена: {price:.2f}"
            )
            trade["hit"].append(name)

    if "TP3" in trade["hit"]:
        alerts.append("🏆 Все три цели достигнуты.")
        STATE["active_trade"] = None

    save_state()
    return alerts


# =====================================================
# TELEGRAM HANDLERS
# =====================================================

async def add_subscriber(update):
    chat_id = update.effective_chat.id

    if chat_id not in STATE["subscribers"]:
        STATE["subscribers"].append(chat_id)
        save_state()


async def send_text(update, text):
    await update.message.reply_text(
        text,
        reply_markup=KEYBOARD
    )


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await add_subscriber(update)

    await send_text(
        update,
        "🥇 GOLD AI PRO 9.0 ULTIMATE ELITE\n\n"
        "✅ Мониторинг рынка включён\n"
        "✅ Новости анализируются\n"
        "✅ Детектор импульсов включён\n"
        "✅ Контроль SL / TP включён\n"
        "✅ M5 / M15 / H1 / H4\n\n"
        "Выбери нужную команду."
    )


async def signal_command(update, context):
    await add_subscriber(update)

    await send_text(update, "🔎 Анализирую рынок...")

    r = await asyncio.to_thread(analyze_market)

    if r.get("error"):
        await send_text(update, format_signal(r))
        return

    await send_text(update, format_signal(r))

    if r["direction"] in ["BUY", "SELL"]:
        create_trade(r)


async def impulse_command(update, context):
    await add_subscriber(update)

    r = await asyncio.to_thread(analyze_market)

    if r.get("error"):
        await send_text(update, format_signal(r))
        return

    await send_text(update, format_impulse(r["impulse"]))


async def news_command(update, context):
    await add_subscriber(update)

    news = await asyncio.to_thread(analyze_news)

    if news["error"]:
        await send_text(
            update,
            "📰 NEWS INTELLIGENCE\n"
            "Нет доступа к новостной ленте.\n"
            + news["error"]
        )
        return

    lines = [
        "📰 GOLD NEWS INTELLIGENCE",
        "━━━━━━━━━━━━━━━━━━",
        f"Оценка влияния: {news['bias']}",
        ""
    ]

    for item in news["news"][:8]:
        lines.append("• " + item["title"])

    lines.append(
        "\nНовости оцениваются автоматически. "
        "Заголовки могут быть неполными."
    )

    await send_text(update, "\n".join(lines))


async def trade_command(update, context):
    await add_subscriber(update)

    trade = STATE.get("active_trade")

    if not trade:
        await send_text(
            update,
            "🛡️ Сейчас нет активного сигнала для контроля."
        )
        return

    await send_text(
        update,
        "🛡️ SMART TRADE MONITOR\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"Направление: {trade['direction']}\n"
        f"ENTRY: {trade['entry']:.2f}\n"
        f"SL: {trade['sl']:.2f}\n"
        f"TP1: {trade['tp1']:.2f}\n"
        f"TP2: {trade['tp2']:.2f}\n"
        f"TP3: {trade['tp3']:.2f}\n"
        f"Достигнутые цели: {', '.join(trade['hit']) or 'нет'}"
    )


async def status_command(update, context):
    await add_subscriber(update)

    await send_text(
        update,
        "🥇 GOLD AI PRO 9.0\n"
        "━━━━━━━━━━━━━━━━━━\n"
        "Режим: автоматический\n"
        f"Проверка: каждые {SCAN_SECONDS // 60} минут\n"
        "Таймфреймы: M5 / M15 / H1 / H4\n"
        "Новости: Google News RSS\n"
        "Импульсы: включены\n"
        "Контроль целей: включён\n"
        "Источник: Yahoo XAUUSD=X\n"
        "Bybit: не используется\n"
        "Точная цена XAUUSD.s: не подтверждена"
    )


async def text_handler(update, context):
    text = update.message.text

    if text == "📊 СИГНАЛ":
        await signal_command(update, context)

    elif text == "🚀 ИМПУЛЬС":
        await impulse_command(update, context)

    elif text == "📰 НОВОСТИ":
        await news_command(update, context)

    elif text == "🛡️ МОЯ СДЕЛКА":
        await trade_command(update, context)

    elif text == "ℹ️ СТАТУС":
        await status_command(update, context)


# =====================================================
# AUTOMATIC MONITORING
# =====================================================

async def auto_scan(context: ContextTypes.DEFAULT_TYPE):
    if not STATE["subscribers"]:
        return

    r = await asyncio.to_thread(analyze_market)

    if r.get("error"):
        log.warning("No fresh market data: %s", r["error"])
        return

    messages = []

    # Signal notification with cooldown.
    direction = r["direction"]
    now = time.time()

    if direction in ["BUY", "SELL"]:
        if (
            STATE["last_signal"] != direction
            or now - STATE["last_signal_time"] > 3600
        ):
            messages.append(format_signal(r))
            STATE["last_signal"] = direction
            STATE["last_signal_time"] = now

            if not STATE.get("active_trade"):
                create_trade(r)

    # Impulse notification with cooldown.
    impulse = r["impulse"]

    if impulse:
        key = impulse["direction"]

        if (
            STATE["last_impulse"] != key
            or now - STATE["last_impulse_time"] > 1800
        ):
            messages.append(format_impulse(impulse))
            STATE["last_impulse"] = key
            STATE["last_impulse_time"] = now

    # Monitor active trade.
    trade_alerts = check_trade(r["price"])
    messages.extend(trade_alerts)

    save_state()

    for message in messages:
        for chat_id in list(STATE["subscribers"]):
            try:
                await context.bot.send_message(
                    chat_id=chat_id,
                    text=message
                )
            except Exception:
                log.exception("Telegram delivery error")


# =====================================================
# MAIN
# =====================================================

def main():
    if not BOT_TOKEN:
        raise RuntimeError(
            "Добавь BOT_TOKEN в Render Environment"
        )

    app = Application.builder().token(BOT_TOKEN).build()

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("signal", signal_command))
    app.add_handler(CommandHandler("impulse", impulse_command))
    app.add_handler(CommandHandler("news", news_command))
    app.add_handler(CommandHandler("trade", trade_command))
    app.add_handler(CommandHandler("status", status_command))

    app.add_handler(
        MessageHandler(
            filters.TEXT & ~filters.COMMAND,
            text_handler
        )
    )

    app.job_queue.run_repeating(
        auto_scan,
        interval=SCAN_SECONDS,
        first=60
    )

    log.info("GOLD AI PRO 9.0 STARTED")
    log.info("Symbol: %s", SYMBOL)
    log.info("Scan: %s seconds", SCAN_SECONDS)

    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
