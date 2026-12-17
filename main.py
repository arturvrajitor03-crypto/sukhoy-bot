
import os
import time
import json
import math
import logging
import asyncio
import threading
import xml.etree.ElementTree as ET

from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import requests

from telegram import Update, ReplyKeyboardMarkup
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    ContextTypes,
    filters,
)

# =========================================================
# GOLD AI PRO 12.0 ELITE
# =========================================================

BOT_TOKEN = (
    os.getenv("BOT_TOKEN", "").strip()
    or os.getenv("TELEGRAM_TOKEN", "").strip()
)

YAHOO_SYMBOL = os.getenv("YAHOO_SYMBOL", "GC=F").strip()

SCAN_SECONDS = max(
    300,
    int(os.getenv("SCAN_SECONDS", "900"))
)

CACHE_SECONDS = max(
    30,
    int(os.getenv("CACHE_SECONDS", "90"))
)

STATE_FILE = os.getenv(
    "STATE_FILE",
    "/tmp/gold_ai_pro_12_state.json"
)

YAHOO_URL = (
    "https://query1.finance.yahoo.com/v8/finance/chart/"
)

NEWS_URL = (
    "https://news.google.com/rss/search?"
    "q=gold+OR+Federal+Reserve+OR+US+inflation"
    "+OR+NFP+when:1d&hl=en-US&gl=US&ceid=US:en"
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s"
)

log = logging.getLogger("GOLD_AI_PRO_12")

HTTP = requests.Session()

HTTP.headers.update({
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 Chrome/120.0 Safari/537.36"
    )
})

KEYBOARD = ReplyKeyboardMarkup(
    [
        ["📊 СИГНАЛ", "🚀 ИМПУЛЬС"],
        ["📰 НОВОСТИ", "🛡️ МОЯ СДЕЛКА"],
        ["🔄 ОБНОВИТЬ", "ℹ️ СТАТУС"]
    ],
    resize_keyboard=True
)

TIMEFRAMES = {
    "M5": {
        "interval": "5m",
        "range": "60d",
        "max_age": 1800
    },
    "M15": {
        "interval": "15m",
        "range": "60d",
        "max_age": 3600
    },
    "H1": {
        "interval": "1h",
        "range": "730d",
        "max_age": 10800
    }
}

UP_WORDS = [
    "gold rises",
    "gold gains",
    "gold higher",
    "dollar falls",
    "dollar weakens",
    "yields fall",
    "rate cut",
    "fed cuts",
    "safe haven",
    "inflation cools"
]

DOWN_WORDS = [
    "gold falls",
    "gold drops",
    "gold lower",
    "dollar rises",
    "dollar strengthens",
    "yields rise",
    "rate hike",
    "fed raises",
    "higher rates",
    "inflation rises"
]

STATE_LOCK = threading.RLock()
CACHE_LOCK = threading.RLock()
NEWS_LOCK = threading.Lock()
DATA_LOCK = threading.Lock()

DATA_CACHE = {}
NEWS_CACHE = {
    "time": 0,
    "data": None
}

STATE = {}


# =========================================================
# KEEP ALIVE SERVER
# =========================================================

class KeepAliveHandler(BaseHTTPRequestHandler):

    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/plain")
        self.end_headers()
        self.wfile.write(b"GOLD AI PRO 12.0 ALIVE")

    def do_HEAD(self):
        self.send_response(200)
        self.end_headers()

    def log_message(self, fmt, *args):
        return


def start_keep_alive_server():

    port = int(os.getenv("PORT", "10000"))

    try:
        server = ThreadingHTTPServer(
            ("0.0.0.0", port),
            KeepAliveHandler
        )

        threading.Thread(
            target=server.serve_forever,
            daemon=True
        ).start()

        log.info("HTTP server started on port %s", port)

    except Exception as e:
        log.exception("HTTP SERVER ERROR: %s", e)


# =========================================================
# STATE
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

    return data


def save_state():

    with STATE_LOCK:
        snapshot = json.dumps(
            STATE,
            ensure_ascii=False
        )

    try:
        folder = os.path.dirname(STATE_FILE)

        if folder:
            os.makedirs(folder, exist_ok=True)

        temp = STATE_FILE + ".tmp"

        with open(temp, "w", encoding="utf-8") as f:
            f.write(snapshot)

        os.replace(temp, STATE_FILE)

    except Exception:
        log.exception("STATE SAVE ERROR")


def add_chat(chat_id):

    with STATE_LOCK:
        if chat_id not in STATE["subscribers"]:
            STATE["subscribers"].append(chat_id)

    save_state()


# =========================================================
# YAHOO FINANCE DATA
# =========================================================

def fetch_candles(name):

    cfg = TIMEFRAMES[name]
    now = time.monotonic()

    with CACHE_LOCK:
        cached = DATA_CACHE.get(name)

        if cached:
            if now - cached["time"] < CACHE_SECONDS:
                return list(cached["candles"])

    with DATA_LOCK:

        now = time.monotonic()

        with CACHE_LOCK:
            cached = DATA_CACHE.get(name)

            if cached:
                if now - cached["time"] < CACHE_SECONDS:
                    return list(cached["candles"])

        params = {
            "range": cfg["range"],
            "interval": cfg["interval"],
            "events": "history"
        }

        url = YAHOO_URL + requests.utils.quote(
            YAHOO_SYMBOL,
            safe=""
        )

        last_error = None

        for attempt in range(3):

            try:
                response = HTTP.get(
                    url,
                    params=params,
                    timeout=25
                )

                if response.status_code == 429:
                    last_error = "Yahoo Finance: ограничение запросов"

                    if attempt < 2:
                        time.sleep(10 * (attempt + 1))
                        continue

                    break

                response.raise_for_status()

                payload = response.json()

                chart = payload.get("chart", {})
                error = chart.get("error")

                if error:
                    raise RuntimeError(str(error))

                results = chart.get("result")

                if not results:
                    raise RuntimeError(
                        "Yahoo Finance не вернул данные"
                    )

                data = results[0]

                timestamps = data.get("timestamp", [])
                quote = data.get("indicators", {}).get(
                    "quote", [{}]
                )[0]

                opens = quote.get("open", [])
                highs = quote.get("high", [])
                lows = quote.get("low", [])
                closes = quote.get("close", [])
                volumes = quote.get("volume", [])

                candles = []

                for i, stamp in enumerate(timestamps):

                    try:
                        o = opens[i]
                        h = highs[i]
                        l = lows[i]
                        c = closes[i]

                        if None in (o, h, l, c):
                            continue

                        candle = {
                            "time": int(stamp),
                            "open": float(o),
                            "high": float(h),
                            "low": float(l),
                            "close": float(c),
                            "volume": float(
                                volumes[i] or 0
                            )
                        }

                        if (
                            candle["open"] <= 0
                            or candle["close"] <= 0
                            or candle["high"] < candle["low"]
                        ):
                            continue

                        candles.append(candle)

                    except (
                        IndexError,
                        TypeError,
                        ValueError
                    ):
                        continue

                candles.sort(key=lambda x: x["time"])

                if len(candles) < 210:
                    raise RuntimeError(
                        f"{name}: мало свечей: {len(candles)}"
                    )

                with CACHE_LOCK:
                    DATA_CACHE[name] = {
                        "time": time.monotonic(),
                        "candles": candles
                    }

                log.info(
                    "YAHOO DATA OK | %s | %s | %s candles",
                    YAHOO_SYMBOL,
                    name,
                    len(candles)
                )

                return list(candles)

            except Exception as e:

                last_error = str(e)

                log.warning(
                    "YAHOO ERROR %s attempt %s: %s",
                    name,
                    attempt + 1,
                    e
                )

                if attempt < 2:
                    time.sleep(5 * (attempt + 1))

        raise RuntimeError(
            last_error or "Не удалось получить котировки"
        )


def get_market():

    result = {}

    for name, cfg in TIMEFRAMES.items():

        candles = fetch_candles(name)

        age = time.time() - candles[-1]["time"]

        if age < -120:
            raise RuntimeError(
                f"{name}: неверное время котировок"
            )

        if age > cfg["max_age"]:
            raise RuntimeError(
                f"{name}: котировки устарели "
                f"({age / 60:.1f} минут)"
            )

        result[name] = candles

    return result


# =========================================================
# INDICATORS
# =========================================================

def ema(values, period):

    if len(values) < period:
        raise RuntimeError("Недостаточно данных EMA")

    alpha = 2 / (period + 1)
    result = [values[0]]

    for value in values[1:]:
        result.append(
            alpha * value + (1 - alpha) * result[-1]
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

    rs = avg_gain / avg_loss

    return 100 - (100 / (1 + rs))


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


# =========================================================
# TIMEFRAME ANALYSIS
# =========================================================

def analyze_frame(candles):

    closed = candles[:-1]

    if len(closed) < 200:
        raise RuntimeError(
            "Недостаточно закрытых свечей"
        )

    closes = [x["close"] for x in closed]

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

    score += 1 if rv > 55 else (
        -1 if rv < 45 else 0
    )

    return {
        "price": price,
        "ema20": e20,
        "ema50": e50,
        "ema200": e200,
        "rsi": rv,
        "macd": mv,
        "macd_signal": ms,
        "atr": atr(closed),
        "score": score,
        "candles": closed
    }


# =========================================================
# H4 AGGREGATION
# =========================================================

def aggregate_h4(h1):

    buckets = {}

    for candle in h1:

        key = (candle["time"] // 14400) * 14400

        if key not in buckets:

            buckets[key] = {
                "time": key,
                "open": candle["open"],
                "high": candle["high"],
                "low": candle["low"],
                "close": candle["close"],
                "volume": candle["volume"],
                "count": 1
            }

        else:

            b = buckets[key]

            b["high"] = max(
                b["high"],
                candle["high"]
            )

            b["low"] = min(
                b["low"],
                candle["low"]
            )

            b["close"] = candle["close"]
            b["volume"] += candle["volume"]
            b["count"] += 1

    current = (int(time.time()) // 14400) * 14400

    result = []

    for key in sorted(buckets):

        b = buckets[key]

        if key < current and b["count"] >= 3:

            result.append({
                "time": b["time"],
                "open": b["open"],
                "high": b["high"],
                "low": b["low"],
                "close": b["close"],
                "volume": b["volume"]
            })

    return result


# =========================================================
# NEWS
# =========================================================

def analyze_news():

    now = time.monotonic()

    with NEWS_LOCK:

        cached = NEWS_CACHE["data"]

        if (
            cached
            and now - NEWS_CACHE["time"] < 600
        ):
            return cached

    try:

        response = HTTP.get(
            NEWS_URL,
            timeout=20
        )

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

            up += sum(
                word in title for word in UP_WORDS
            )

            down += sum(
                word in title for word in DOWN_WORDS
            )

        if up > down:
            bias = "ВОЗМОЖНО ПОДДЕРЖИВАЕТ РОСТ"

        elif down > up:
            bias = "ВОЗМОЖНО ДАВИТ НА ЗОЛОТО"

        else:
            bias = "НЕЙТРАЛЬНО / СМЕШАННО"

        result = {
            "items": items,
            "bias": bias,
            "error": None
        }

        with NEWS_LOCK:
            NEWS_CACHE["time"] = time.monotonic()
            NEWS_CACHE["data"] = result

        return result

    except Exception as e:

        log.warning("NEWS ERROR: %s", e)

        return {
            "items": [],
            "bias": "НЕТ ДАННЫХ",
            "error": str(e)
        }


# =========================================================
# IMPULSE DETECTOR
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
        reasons.append("Ускорение движения цены")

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

        if recent_avg < old_avg * 0.8:
            points += 1
            reasons.append("Сжатие волатильности")

    if direction == "UP" and m15["score"] > 0:

        points += 1
        reasons.append("Поддержка тренда M15")

    if direction == "DOWN" and m15["score"] < 0:

        points += 1
        reasons.append("Поддержка тренда M15")

    if not direction or points < 3:
        return None

    return {
        "direction": direction,
        "points": points,
        "price": last["close"],
        "reasons": reasons
    }


# =========================================================
# REVERSAL WARNING
# =========================================================

def detect_reversal(m5, m15):

    a = m5["candles"]

    if len(a) < 10:
        return None

    last = a[-1]
    previous = a[-2]

    bullish = (
        last["close"] > last["open"]
        and previous["close"] < previous["open"]
        and last["close"] > previous["open"]
    )

    bearish = (
        last["close"] < last["open"]
        and previous["close"] > previous["open"]
        and last["close"] < previous["open"]
    )

    if bullish and m15["score"] < 0:
        return "ВОЗМОЖНЫЙ РАЗВОРОТ ВВЕРХ"

    if bearish and m15["score"] > 0:
        return "ВОЗМОЖНЫЙ РАЗВОРОТ ВНИЗ"

    return None


# =========================================================
# FULL MARKET ANALYSIS
# =========================================================

def analyze_market():

    try:

        raw = get_market()

        h4 = aggregate_h4(raw["H1"])

        if len(h4) < 200:

            raise RuntimeError(
                "Недостаточно истории для H4: "
                f"{len(h4)} свечей. "
                "Ждём больше исторических данных."
            )

        frames = {
            "M5": analyze_frame(raw["M5"]),
            "M15": analyze_frame(raw["M15"]),
            "H1": analyze_frame(raw["H1"]),
            "H4": analyze_frame(h4)
        }

        m5 = frames["M5"]
        m15 = frames["M15"]
        h1 = frames["H1"]
        h4f = frames["H4"]

        total = (
            m5["score"]
            + 2 * m15["score"]
            + 3 * h1["score"]
            + 3 * h4f["score"]
        )

        direction = "WAIT"

        if (
            total >= 18
            and m15["score"] >= 2
            and h1["score"] >= 3
            and h4f["score"] >= 3
        ):
            direction = "BUY"

        elif (
            total <= -18
            and m15["score"] <= -2
            and h1["score"] <= -3
            and h4f["score"] <= -3
        ):
            direction = "SELL"

        price = m5["price"]
        risk = 1.5 * m15["atr"]

        if not math.isfinite(risk) or risk <= 0:
            raise RuntimeError("Некорректное значение ATR")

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
            "reversal": detect_reversal(m5, m15),
            "news": analyze_news(),
            "error": None
        }

    except Exception as e:

        log.exception("MARKET ANALYSIS ERROR")

        return {
            "direction": "WAIT",
            "error": str(e)
        }


# =========================================================
# SIGNAL FORMAT
# =========================================================

def format_signal(r):

    if r.get("error"):

        return (
            "🥇 GOLD AI PRO 12.0 ELITE\n"
            "━━━━━━━━━━━━━━━━━━\n"
            "🟡 WAIT — ОЖИДАНИЕ\n"
            "━━━━━━━━━━━━━━━━━━\n"
            "❌ НЕТ НАДЁЖНЫХ ДАННЫХ\n"
            f"Причина: {r['error']}\n"
            "Сигнал по старой цене запрещён."
        )

    titles = {
        "BUY": "🟢 BUY — ПОКУПКА",
        "SELL": "🔴 SELL — ПРОДАЖА",
        "WAIT": "🟡 WAIT — ОЖИДАНИЕ"
    }

    lines = [
        "🥇 GOLD AI PRO 12.0 ELITE",
        "━━━━━━━━━━━━━━━━━━",
        titles[r["direction"]],
        "━━━━━━━━━━━━━━━━━━",
        f"💰 ЦЕНА: {r['price']:.2f}",
        f"📊 БАЛЛЫ: {r['score']:+d}",
        f"📏 ATR M15: {r['atr']:.2f}",
        "━━━━━━━━━━━━━━━━━━",
        "📡 АНАЛИЗ ТАЙМФРЕЙМОВ"
    ]

    for name in ["M5", "M15", "H1", "H4"]:

        x = r["frames"][name]

        lines.append(
            f"{name}: RSI {x['rsi']:.1f} | "
            f"EMA20 {x['ema20']:.2f} | "
            f"БАЛЛЫ {x['score']:+d}"
        )

    if r["direction"] in ["BUY", "SELL"]:

        lines.extend([
            "━━━━━━━━━━━━━━━━━━",
            f"🎯 ENTRY: {r['price']:.2f}",
            f"🛑 STOP LOSS: {r['sl']:.2f}",
            f"✅ TAKE PROFIT 1: {r['tp1']:.2f}",
            f"✅ TAKE PROFIT 2: {r['tp2']:.2f}",
            f"🏆 TAKE PROFIT 3: {r['tp3']:.2f}"
        ])

    else:

        lines.append(
            "Нет достаточного подтверждения BUY или SELL."
        )

    if r.get("reversal"):
        lines.append(
            "⚠️ " + r["reversal"]
        )

    lines.extend([
        "━━━━━━━━━━━━━━━━━━",
        "📰 НОВОСТИ: " + r["news"]["bias"],
        "📡 ИСТОЧНИК: Yahoo Finance",
        f"📈 СИМВОЛ: {YAHOO_SYMBOL}",
        "⚠️ Это фьючерсная цена, не точная цена брокера."
    ])

    return "\n".join(lines)


# =========================================================
# IMPULSE FORMAT
# =========================================================

def format_impulse(imp):

    if not imp:

        return (
            "🚀 BIG IMPULSE DETECTOR\n"
            "━━━━━━━━━━━━━━━━━━\n"
            "🟡 НЕТ ПОДТВЕРЖДЁННОГО ИМПУЛЬСА\n"
            "Сильного движения пока не обнаружено.\n"
            "Мониторинг продолжается."
        )

    title = (
        "🚀 ВОЗМОЖЕН ИМПУЛЬС ВВЕРХ"
        if imp["direction"] == "UP"
        else "🔻 ВОЗМОЖЕН ИМПУЛЬС ВНИЗ"
    )

    return (
        "🥇 GOLD AI PRO 12.0\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"{title}\n"
        f"💰 ЦЕНА: {imp['price']:.2f}\n"
        f"⚡ СИЛА ПРИЗНАКОВ: {imp['points']}/5\n"
        "━━━━━━━━━━━━━━━━━━\n"
        "ПРИЧИНЫ:\n"
        + "\n".join(
            "• " + x for x in imp["reasons"]
        )
        + "\n━━━━━━━━━━━━━━━━━━\n"
        "⚠️ Это предупреждение, не гарантия движения."
    )


# =========================================================
# NEWS FORMAT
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
        "\n⚠️ Заголовки не гарантируют направление рынка."
    )

    return "\n".join(lines)


# =========================================================
# TRADE MANAGEMENT
# =========================================================

def create_trade(r):

    if r["direction"] not in ["BUY", "SELL"]:
        return False

    with STATE_LOCK:

        if STATE.get("active_trade"):
            return False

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

    return True


def check_trade(price):

    alerts = []
    changed = False

    with STATE_LOCK:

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

        if stopped:

            alerts.append(
                f"🛑 STOP LOSS ДОСТИГНУТ. Цена: {price:.2f}"
            )

            STATE["active_trade"] = None
            changed = True

        else:

            if near and "STOP_WARNING" not in trade["hit"]:

                alerts.append(
                    "⚠️ ЦЕНА ПРИБЛИЖАЕТСЯ К STOP LOSS."
                )

                trade["hit"].append("STOP_WARNING")
                changed = True

            for label, reached in targets:

                if reached and label not in trade["hit"]:

                    alerts.append(
                        f"🎯 {label} ДОСТИГНУТ. Цена: {price:.2f}"
                    )

                    trade["hit"].append(label)
                    changed = True

            if "TP3" in trade["hit"]:

                alerts.append(
                    "🏆 TP3 ДОСТИГНУТ. СЦЕНАРИЙ ЗАВЕРШЁН."
                )

                STATE["active_trade"] = None
                changed = True

    if changed:
        save_state()

    return alerts


# =========================================================
# TELEGRAM SEND
# =========================================================

async def send(update, message):

    if update.effective_message:

        await update.effective_message.reply_text(
            message,
            reply_markup=KEYBOARD
        )


# =========================================================
# START
# =========================================================

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):

    add_chat(update.effective_chat.id)

    await send(
        update,
        "🥇 GOLD AI PRO 12.0 ELITE\n"
        "━━━━━━━━━━━━━━━━━━\n"
        "✅ BUY / SELL / WAIT\n"
        "✅ ENTRY / SL / TP1 / TP2 / TP3\n"
        "✅ M5 / M15 / H1 / H4\n"
        "✅ АНАЛИЗ НОВОСТЕЙ\n"
        "✅ BIG IMPULSE DETECTOR\n"
        "✅ REVERSAL WARNING\n"
        "✅ SMART TRADE MONITOR\n"
        "✅ АВТОМАТИЧЕСКОЕ СКАНИРОВАНИЕ\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"Источник: Yahoo Finance {YAHOO_SYMBOL}\n"
        f"Интервал: {SCAN_SECONDS} секунд\n\n"
        "Выбери команду ниже."
    )


# =========================================================
# SIGNAL
# =========================================================

async def signal(update, context):

    add_chat(update.effective_chat.id)

    await send(update, "🔎 АНАЛИЗИРУЮ РЫНОК...")

    r = await asyncio.to_thread(analyze_market)

    await send(update, format_signal(r))

    if (
        not r.get("error")
        and r["direction"] in ["BUY", "SELL"]
    ):

        created = create_trade(r)

        if not created:

            await send(
                update,
                "ℹ️ Уже есть активная сделка. "
                "Она не была перезаписана."
            )


# =========================================================
# IMPULSE
# =========================================================

async def impulse(update, context):

    add_chat(update.effective_chat.id)

    await send(update, "🚀 ПРОВЕРЯЮ ИМПУЛЬС...")

    r = await asyncio.to_thread(analyze_market)

    if r.get("error"):

        await send(update, format_signal(r))

    else:

        await send(
            update,
            format_impulse(r["impulse"])
        )

        if r.get("reversal"):

            await send(
                update,
                "⚠️ " + r["reversal"]
            )


# =========================================================
# NEWS
# =========================================================

async def news(update, context):

    add_chat(update.effective_chat.id)

    await send(update, "📰 ПРОВЕРЯЮ НОВОСТИ...")

    n = await asyncio.to_thread(analyze_news)

    await send(update, format_news(n))


# =========================================================
# TRADE STATUS
# =========================================================

async def trade_status(update, context):

    add_chat(update.effective_chat.id)

    with STATE_LOCK:

        t = STATE.get("active_trade")

        if t:
            t = dict(t)
            t["hit"] = list(t.get("hit", []))

    if not t:

        await send(
            update,
            "🛡️ НЕТ АКТИВНОЙ СДЕЛКИ."
        )

        return

    await send(
        update,
        "🛡️ SMART TRADE MONITOR\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"НАПРАВЛЕНИЕ: {t['direction']}\n"
        f"ENTRY: {t['entry']:.2f}\n"
        f"STOP LOSS: {t['sl']:.2f}\n"
        f"TP1: {t['tp1']:.2f}\n"
        f"TP2: {t['tp2']:.2f}\n"
        f"TP3: {t['tp3']:.2f}\n"
        "━━━━━━━━━━━━━━━━━━\n"
        "ДОСТИГНУТО: "
        + (", ".join(t["hit"]) or "НЕТ")
    )


# =========================================================
# STATUS
# =========================================================

async def status(update, context):

    add_chat(update.effective_chat.id)

    with STATE_LOCK:
        subscribers = len(STATE["subscribers"])
        active = bool(STATE.get("active_trade"))

    await send(
        update,
        "🥇 GOLD AI PRO 12.0 STATUS\n"
        "━━━━━━━━━━━━━━━━━━\n"
        "СИСТЕМА: ONLINE\n"
        f"ИНСТРУМЕНТ: {YAHOO_SYMBOL}\n"
        "ИСТОЧНИК: Yahoo Finance\n"
        f"СКАНИРОВАНИЕ: {SCAN_SECONDS} сек.\n"
        "ТАЙМФРЕЙМЫ: M5 / M15 / H1 / H4\n"
        "НОВОСТИ: Google News RSS\n"
        "ИМПУЛЬСЫ: ON\n"
        "РАЗВОРОТЫ: ON\n"
        f"АКТИВНАЯ СДЕЛКА: {'ДА' if active else 'НЕТ'}\n"
        f"ПОДПИСЧИКИ: {subscribers}\n"
        "━━━━━━━━━━━━━━━━━━\n"
        "Старые котировки не используются."
    )


# =========================================================
# REFRESH
# =========================================================

async def refresh(update, context):

    add_chat(update.effective_chat.id)

    with CACHE_LOCK:
        DATA_CACHE.clear()

    await send(
        update,
        "🔄 КЭШ ОЧИЩЕН. ПРОВЕРЯЮ НОВЫЕ ДАННЫЕ..."
    )

    r = await asyncio.to_thread(analyze_market)

    await send(update, format_signal(r))


# =========================================================
# BUTTON ROUTER
# =========================================================

async def text_handler(update, context):

    if not update.message or not update.message.text:
        return

    text = update.message.text.strip().upper()

    routes = {
        "📊 СИГНАЛ": signal,
        "СИГНАЛ": signal,
        "SIGNAL": signal,
        "📊 SIGNAL": signal,

        "🚀 ИМПУЛЬС": impulse,
        "ИМПУЛЬС": impulse,
        "IMPULSE": impulse,

        "📰 НОВОСТИ": news,
        "НОВОСТИ": news,
        "NEWS": news,

        "🛡️ МОЯ СДЕЛКА": trade_status,
        "МОЯ СДЕЛКА": trade_status,
        "TRADE": trade_status,

        "ℹ️ СТАТУС": status,
        "СТАТУС": status,
        "STATUS": status,

        "🔄 ОБНОВИТЬ": refresh,
        "ОБНОВИТЬ": refresh,
        "REFRESH": refresh
    }

    handler = routes.get(text)

    if handler:
        await handler(update, context)

    else:
        await send(
            update,
            "Выбери команду на клавиатуре."
        )


# =========================================================
# AUTOMATIC MONITORING
# =========================================================

async def auto_scan(context):

    with STATE_LOCK:
        subscribers = list(STATE["subscribers"])

    if not subscribers:
        return

    log.info("AUTO SCAN START")

    r = await asyncio.to_thread(analyze_market)

    if r.get("error"):

        log.warning(
            "AUTO SCAN NO DATA: %s",
            r["error"]
        )

        return

    now = time.time()
    messages = []

    if r["direction"] in ["BUY", "SELL"]:

        with STATE_LOCK:

            should_send = (
                STATE["last_signal"] != r["direction"]
                or now - STATE["last_signal_time"] > 3600
            )

            if should_send:

                STATE["last_signal"] = r["direction"]
                STATE["last_signal_time"] = now

                no_trade = not STATE.get("active_trade")

            else:
                no_trade = False

        if should_send:

            messages.append(format_signal(r))

            if no_trade:
                create_trade(r)

    imp = r["impulse"]

    if imp:

        with STATE_LOCK:

            key = imp["direction"]

            should_send_impulse = (
                STATE["last_impulse"] != key
                or now - STATE["last_impulse_time"] > 1800
            )

            if should_send_impulse:

                STATE["last_impulse"] = key
                STATE["last_impulse_time"] = now

        if should_send_impulse:
            messages.append(format_impulse(imp))

    if r.get("reversal"):
        messages.append(
            "⚠️ " + r["reversal"]
        )

    messages.extend(
        check_trade(r["price"])
    )

    save_state()

    for chat_id in subscribers:

        for message in messages:

            try:

                await context.bot.send_message(
                    chat_id=chat_id,
                    text=message,
                    reply_markup=KEYBOARD
                )

            except Exception:

                log.exception(
                    "SEND ERROR | chat=%s",
                    chat_id
                )

    log.info("AUTO SCAN FINISHED")


# =========================================================
# ERROR HANDLER
# =========================================================

async def error_handler(update, context):

    log.error(
        "TELEGRAM ERROR",
        exc_info=context.error
    )

    if update and update.effective_message:

        try:

            await update.effective_message.reply_text(
                "⚠️ Ошибка Telegram. "
                "Подробности смотри в Render Logs."
            )

        except Exception:
            pass


# =========================================================
# MAIN
# =========================================================

def main():

    global STATE

    STATE = load_state()

    start_keep_alive_server()

    if not BOT_TOKEN:

        raise RuntimeError(
            "Добавь BOT_TOKEN в Render Environment"
        )

    log.info("====================================")
    log.info("GOLD AI PRO 12.0 ELITE STARTING")
    log.info("Yahoo symbol: %s", YAHOO_SYMBOL)
    log.info("Scan seconds: %s", SCAN_SECONDS)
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
        CommandHandler("refresh", refresh)
    )

    app.add_handler(
        MessageHandler(
            filters.TEXT & ~filters.COMMAND,
            text_handler
        )
    )

    app.add_error_handler(error_handler)

    if app.job_queue:

        app.job_queue.run_repeating(
            auto_scan,
            interval=SCAN_SECONDS,
            first=60,
            name="gold_auto_monitor"
        )

    else:

        raise RuntimeError(
            "JobQueue отсутствует. "
            "Установи python-telegram-bot[job-queue]."
        )

    log.info("Telegram polling starting")

    app.run_polling(
        drop_pending_updates=True
    )


if __name__ == "__main__":
    main()
