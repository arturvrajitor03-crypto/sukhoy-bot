
import os
import time
import json
import asyncio
import logging
import requests
import xml.etree.ElementTree as ET

from telegram import Update, ReplyKeyboardMarkup
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    ContextTypes,
    filters,
)

# =====================================================
# GOLD AI PRO 10.0 ELITE
# BYBIT MARKET DATA
# =====================================================

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
SYMBOL = os.getenv("BYBIT_SYMBOL", "XAUTUSDT").upper().strip()
CATEGORY = os.getenv("BYBIT_CATEGORY", "spot").lower().strip()
SCAN_SECONDS = max(60, int(os.getenv("SCAN_SECONDS", "300")))
STATE_FILE = os.getenv("STATE_FILE", "/tmp/gold_ai_state.json")

BASE_URL = "https://api.bybit.com"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s"
)
log = logging.getLogger("GOLD_AI_PRO")

HTTP = requests.Session()
HTTP.headers.update({"User-Agent": "GOLD-AI-PRO/10.0"})

TIMEFRAMES = {
    "M5": "5",
    "M15": "15",
    "H1": "60",
    "H4": "240",
}

KEYBOARD = ReplyKeyboardMarkup(
    [
        ["📊 СИГНАЛ", "🚀 ИМПУЛЬС"],
        ["📰 НОВОСТИ", "🛡️ МОЯ СДЕЛКА"],
        ["ℹ️ СТАТУС"],
    ],
    resize_keyboard=True
)

NEWS_URL = (
    "https://news.google.com/rss/search?"
    "q=gold+OR+Federal+Reserve+OR+US+inflation+OR+NFP+when:1d"
    "&hl=en-US&gl=US&ceid=US:en"
)

UP_WORDS = [
    "gold rises", "gold gains", "gold jumps",
    "dollar falls", "dollar weakens",
    "rate cut", "yields fall", "safe haven"
]

DOWN_WORDS = [
    "gold falls", "gold drops", "gold tumbles",
    "dollar rises", "dollar strengthens",
    "rate hike", "yields rise"
]


# =====================================================
# STATE
# =====================================================

def load_state():
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
            if isinstance(data, dict):
                return data
    except Exception:
        pass

    return {
        "subscribers": [],
        "active_trade": None,
        "last_signal": "",
        "last_signal_time": 0,
        "last_impulse": "",
        "last_impulse_time": 0,
    }


STATE = load_state()

for key, default in {
    "subscribers": [],
    "active_trade": None,
    "last_signal": "",
    "last_signal_time": 0,
    "last_impulse": "",
    "last_impulse_time": 0,
}.items():
    STATE.setdefault(key, default)


def save_state():
    try:
        tmp = STATE_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(STATE, f, ensure_ascii=False)
        os.replace(tmp, STATE_FILE)
    except Exception:
        log.exception("State save error")


def add_subscriber(chat_id):
    if chat_id not in STATE["subscribers"]:
        STATE["subscribers"].append(chat_id)
        save_state()


# =====================================================
# BYBIT API
# =====================================================

def bybit_get(path, params):
    response = HTTP.get(
        BASE_URL + path,
        params=params,
        timeout=15
    )
    response.raise_for_status()

    data = response.json()

    if data.get("retCode") != 0:
        raise RuntimeError(
            f"Bybit {data.get('retCode')}: {data.get('retMsg')}"
        )

    return data.get("result", {})


def check_symbol():
    result = bybit_get(
        "/v5/market/instruments-info",
        {
            "category": CATEGORY,
            "symbol": SYMBOL
        }
    )

    instruments = result.get("list", [])

    if not instruments:
        raise RuntimeError(
            f"BYBIT не нашёл {SYMBOL} в категории {CATEGORY}. "
            "Проверь название инструмента и категорию."
        )

    log.info(
        "Bybit instrument confirmed: %s / %s",
        CATEGORY, SYMBOL
    )


def fetch_candles(interval):
    result = bybit_get(
        "/v5/market/kline",
        {
            "category": CATEGORY,
            "symbol": SYMBOL,
            "interval": interval,
            "limit": 1000
        }
    )

    raw = result.get("list", [])

    candles = []

    for item in reversed(raw):
        candles.append({
            "time": int(item[0]) // 1000,
            "open": float(item[1]),
            "high": float(item[2]),
            "low": float(item[3]),
            "close": float(item[4]),
            "volume": float(item[5]),
        })

    if len(candles) < 220:
        raise RuntimeError(
            f"Мало свечей для интервала {interval}: {len(candles)}"
        )

    return candles


def get_live_price():
    result = bybit_get(
        "/v5/market/tickers",
        {
            "category": CATEGORY,
            "symbol": SYMBOL
        }
    )

    items = result.get("list", [])

    if not items:
        raise RuntimeError("Bybit не вернул текущую цену")

    price = float(items[0]["lastPrice"])

    if price <= 0:
        raise RuntimeError("Некорректная цена Bybit")

    return price


def get_market():
    result = {}

    for name, interval in TIMEFRAMES.items():
        candles = fetch_candles(interval)

        # Убираем незакрытую свечу
        closed = candles[:-1]

        if len(closed) < 200:
            raise RuntimeError(f"{name}: мало закрытых свечей")

        duration = int(interval) * 60
        age = time.time() - (
            closed[-1]["time"] + duration
        )

        if age < -120 or age > duration * 2:
            raise RuntimeError(
                f"{name}: устаревшие данные ({age / 60:.1f} мин.)"
            )

        result[name] = closed

    price = get_live_price()

    return result, price


# =====================================================
# INDICATORS
# =====================================================

def ema(values, period):
    alpha = 2 / (period + 1)
    result = [values[0]]

    for value in values[1:]:
        result.append(
            alpha * value + (1 - alpha) * result[-1]
        )

    return result


def rsi(values, period=14):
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


def calculate_atr(candles, period=14):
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
    closes = [c["close"] for c in candles]

    price = closes[-1]

    e20 = ema(closes, 20)[-1]
    e50 = ema(closes, 50)[-1]
    e200 = ema(closes, 200)[-1]

    rv = rsi(closes)
    mv, ms = macd(closes)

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
        "atr": calculate_atr(candles),
        "score": score,
    }


# =====================================================
# NEWS ANALYSIS
# =====================================================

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
            bias = "ВОЗМОЖНО ПОДДЕРЖИВАЕТ РОСТ"
        elif down > up:
            bias = "ВОЗМОЖНО ДАВИТ НА ЗОЛОТО"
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


# =====================================================
# IMPULSE DETECTOR
# =====================================================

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

        if direction is None:
            direction = "UP" if movement > 0 else "DOWN"

        reasons.append("Ускорение движения цены")

    body = abs(last["close"] - last["open"])

    if body >= volatility * 0.6:
        points += 1
        reasons.append("Сильная свеча")

    if direction == "UP" and m15["score"] > 0:
        points += 1
        reasons.append("Подтверждение M15")

    if direction == "DOWN" and m15["score"] < 0:
        points += 1
        reasons.append("Подтверждение M15")

    if not direction or points < 3:
        return None

    return {
        "direction": direction,
        "points": points,
        "price": last["close"],
        "reasons": reasons
    }


# =====================================================
# MARKET ANALYSIS
# =====================================================

def analyze_market():
    try:
        raw, live_price = get_market()

        frames = {
            name: {
                **analyze_frame(candles),
                "candles": candles
            }
            for name, candles in raw.items()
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
            total >= 25
            and m15["score"] >= 3
            and h1["score"] >= 3
            and h4["score"] >= 3
        ):
            direction = "BUY"

        elif (
            total <= -25
            and m15["score"] <= -3
            and h1["score"] <= -3
            and h4["score"] <= -3
        ):
            direction = "SELL"

        atr_value = m15["atr"]
        risk = atr_value * 1.5

        sl = tp1 = tp2 = tp3 = None

        if direction == "BUY":
            sl = live_price - risk
            tp1 = live_price + risk
            tp2 = live_price + risk * 2
            tp3 = live_price + risk * 3

        elif direction == "SELL":
            sl = live_price + risk
            tp1 = live_price - risk
            tp2 = live_price - risk * 2
            tp3 = live_price - risk * 3

        impulse = detect_impulse(m5, m15)

        return {
            "direction": direction,
            "price": live_price,
            "score": total,
            "atr": atr_value,
            "sl": sl,
            "tp1": tp1,
            "tp2": tp2,
            "tp3": tp3,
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


# =====================================================
# MESSAGE FORMATTING
# =====================================================

def format_signal(r):
    if r.get("error"):
        return (
            "🥇 GOLD AI PRO 10.0\n"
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
        "🥇 GOLD AI PRO 10.0 ELITE",
        "━━━━━━━━━━━━━━━━━━",
        titles[r["direction"]],
        "━━━━━━━━━━━━━━━━━━",
        f"💰 BYBIT PRICE: {r['price']:.2f}",
        f"📊 СИЛА ТРЕНДА: {r['score']:+d}",
        f"📏 ATR M15: {r['atr']:.2f}",
        "━━━━━━━━━━━━━━━━━━",
        "📡 АНАЛИЗ ТАЙМФРЕЙМОВ"
    ]

    for name in ["M5", "M15", "H1", "H4"]:
        x = r["frames"][name]

        lines.append(
            f"{name} | RSI {x['rsi']:.1f} | "
            f"EMA20 {x['ema20']:.2f} | "
            f"Оценка {x['score']:+d}"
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
            "Подтверждения недостаточно.\n"
            "Не входить. Ждём лучшую точку."
        )

    lines += [
        "━━━━━━━━━━━━━━━━━━",
        f"📡 ИСТОЧНИК: BYBIT {CATEGORY}/{SYMBOL}",
        "⚠️ Анализ не гарантирует результат."
    ]

    return "\n".join(lines)


def format_impulse(imp):
    if not imp:
        return (
            "🚀 BIG IMPULSE DETECTOR\n"
            "━━━━━━━━━━━━━━━━━━\n"
            "🟡 СИЛЬНЫЙ ИМПУЛЬС НЕ ПОДТВЕРЖДЁН.\n\n"
            "Мониторинг продолжается.\n"
            "Ждём пробой и ускорение цены."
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
        "━━━━━━━━━━━━━━━━━━\n"
        f"💰 Цена: {imp['price']:.2f}\n"
        f"⚡ Сила признаков: {imp['points']}/5\n\n"
        "ПРИЧИНЫ:\n"
        + "\n".join("• " + x for x in imp["reasons"])
        + "\n\n⚠️ Предупреждение, не гарантия движения."
    )


def format_news(n):
    lines = [
        "📰 GOLD NEWS INTELLIGENCE",
        "━━━━━━━━━━━━━━━━━━",
        f"Оценка фона: {n['bias']}",
        ""
    ]

    if n["error"]:
        lines.append("Новости временно недоступны.")
        lines.append(n["error"])
    else:
        for item in n["items"][:8]:
            lines.append("• " + item["title"])

    lines.append(
        "\n⚠️ Анализ заголовков не предсказывает "
        "будущую цену с гарантией."
    )

    return "\n".join(lines)


# =====================================================
# TRADE CONTROL
# =====================================================

def create_trade(r):
    if r["direction"] not in ["BUY", "SELL"]:
        return

    if STATE.get("active_trade"):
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


def check_trade(price):
    trade = STATE.get("active_trade")

    if not trade:
        return []

    direction = trade["direction"]
    hit = trade["hit"]

    if direction == "BUY":
        stopped = price <= trade["sl"]
        near = price <= (
            trade["sl"] + (trade["entry"] - trade["sl"]) * 0.2
        )

        targets = [
            ("TP1", price >= trade["tp1"]),
            ("TP2", price >= trade["tp2"]),
            ("TP3", price >= trade["tp3"])
        ]

    else:
        stopped = price >= trade["sl"]
        near = price >= (
            trade["sl"] - (trade["sl"] - trade["entry"]) * 0.2
        )

        targets = [
            ("TP1", price <= trade["tp1"]),
            ("TP2", price <= trade["tp2"]),
            ("TP3", price <= trade["tp3"])
        ]

    alerts = []

    if stopped:
        alerts.append(
            f"🛑 STOP LOSS ДОСТИГНУТ!\nЦена: {price:.2f}"
        )
        STATE["active_trade"] = None
        save_state()
        return alerts

    if near and "STOP_WARNING" not in hit:
        alerts.append(
            "⚠️ ВНИМАНИЕ! Цена приближается к STOP LOSS."
        )
        hit.append("STOP_WARNING")

    for label, reached in targets:
        if reached and label not in hit:
            alerts.append(
                f"🎯 {label} ДОСТИГНУТ!\nЦена: {price:.2f}"
            )
            hit.append(label)

    if "TP3" in hit:
        alerts.append("🏆 TP3 ДОСТИГНУТ. СЦЕНАРИЙ ЗАВЕРШЁН.")
        STATE["active_trade"] = None

    save_state()
    return alerts


# =====================================================
# TELEGRAM HANDLERS
# =====================================================

async def send(update, message):
    await update.effective_message.reply_text(
        message,
        reply_markup=KEYBOARD
    )


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    add_subscriber(update.effective_chat.id)

    await send(
        update,
        "🥇 GOLD AI PRO 10.0 ELITE\n"
        "━━━━━━━━━━━━━━━━━━\n"
        "✅ BYBIT мониторинг\n"
        "✅ BUY / SELL / WAIT\n"
        "✅ Новости золота\n"
        "✅ Детектор импульсов\n"
        "✅ Контроль STOP LOSS\n"
        "✅ Контроль TP1 / TP2 / TP3\n"
        "✅ M5 / M15 / H1 / H4\n\n"
        "Выбирай команду ниже."
    )


async def signal(update, context):
    add_subscriber(update.effective_chat.id)

    await send(update, "🔎 ПРОВЕРЯЮ BYBIT...")

    r = await asyncio.to_thread(analyze_market)

    await send(update, format_signal(r))

    if not r.get("error"):
        create_trade(r)


async def impulse(update, context):
    add_subscriber(update.effective_chat.id)

    await send(update, "🚀 АНАЛИЗИРУЮ ИМПУЛЬС...")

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
            "🛡️ НЕТ АКТИВНОЙ СДЕЛКИ ДЛЯ КОНТРОЛЯ."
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
        f"Достигнуто: {', '.join(t['hit']) or 'нет'}"
    )


async def status(update, context):
    add_subscriber(update.effective_chat.id)

    await send(
        update,
        "🥇 GOLD AI PRO 10.0\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"Биржа: BYBIT\n"
        f"Категория: {CATEGORY}\n"
        f"Инструмент: {SYMBOL}\n"
        f"Интервал проверки: {SCAN_SECONDS} сек.\n"
        "Таймфреймы: M5 / M15 / H1 / H4\n"
        "Новости: Google News RSS\n"
        "Импульсы: включены\n"
        "Контроль SL / TP: включён"
    )


async def text_handler(update, context):
    text = (update.message.text or "").strip()

    routes = {
        "📊 СИГНАЛ": signal,
        "🚀 ИМПУЛЬС": impulse,
        "📰 НОВОСТИ": news,
        "🛡️ МОЯ СДЕЛКА": trade_status,
        "ℹ️ СТАТУС": status,
    }

    handler = routes.get(text)

    if handler:
        await handler(update, context)


# =====================================================
# AUTOMATIC MONITOR
# =====================================================

async def monitor_loop(app):
    while True:
        try:
            if STATE["subscribers"]:
                r = await asyncio.to_thread(analyze_market)

                if not r.get("error"):
                    now = time.time()
                    messages = []

                    direction = r["direction"]

                    if direction in ["BUY", "SELL"]:
                        if (
                            STATE["last_signal"] != direction
                            or now - STATE["last_signal_time"] >= 3600
                        ):
                            messages.append(format_signal(r))

                            STATE["last_signal"] = direction
                            STATE["last_signal_time"] = now

                            create_trade(r)

                    impulse_result = r["impulse"]

                    if impulse_result:
                        key = impulse_result["direction"]

                        if (
                            STATE["last_impulse"] != key
                            or now - STATE["last_impulse_time"] >= 1800
                        ):
                            messages.append(
                                format_impulse(impulse_result)
                            )

                            STATE["last_impulse"] = key
                            STATE["last_impulse_time"] = now

                    messages.extend(check_trade(r["price"]))
                    save_state()

                    for chat_id in list(STATE["subscribers"]):
                        for message in messages:
                            try:
                                await app.bot.send_message(
                                    chat_id=chat_id,
                                    text=message
                                )
                            except Exception:
                                log.exception(
                                    "Telegram send error"
                                )

                else:
                    log.warning(
                        "Monitoring: %s",
                        r["error"]
                    )

        except Exception:
            log.exception("Monitor loop error")

        await asyncio.sleep(SCAN_SECONDS)


# =====================================================
# ERROR HANDLER
# =====================================================

async def error_handler(update, context):
    log.error(
        "Telegram error",
        exc_info=context.error
    )


# =====================================================
# SAFE ASYNC START
# =====================================================

async def main():
    if not BOT_TOKEN:
        raise RuntimeError(
            "BOT_TOKEN не установлен в Render Environment"
        )

    if CATEGORY not in ("spot", "linear", "inverse"):
        raise RuntimeError("Неверный BYBIT_CATEGORY")

    log.info("GOLD AI PRO 10.0 starting")
    log.info("Symbol: %s | Category: %s", SYMBOL, CATEGORY)

    await asyncio.to_thread(check_symbol)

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

    await app.initialize()

    # Удаляем webhook перед использованием polling
    await app.bot.delete_webhook(drop_pending_updates=True)

    await app.start()

    if app.updater is None:
        raise RuntimeError("Telegram updater недоступен")

    await app.updater.start_polling(
        drop_pending_updates=True
    )

    log.info("Telegram polling started")
    log.info("GOLD AI PRO 10.0 READY")

    monitor_task = asyncio.create_task(
        monitor_loop(app)
    )

    try:
        await asyncio.Event().wait()

    finally:
        monitor_task.cancel()

        try:
            await monitor_task
        except asyncio.CancelledError:
            pass

        await app.updater.stop()
        await app.stop()
        await app.shutdown()


if __name__ == "__main__":
    asyncio.run(main())
