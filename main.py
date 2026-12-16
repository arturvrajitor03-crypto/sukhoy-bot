
import os
import time
import json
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
# GOLD AI PRO 11.2 ELITE
# API CACHE + RATE LIMIT PROTECTION
# =========================================================

BOT_TOKEN = (
    os.getenv("BOT_TOKEN", "").strip()
    or os.getenv("TELEGRAM_TOKEN", "").strip()
)

API_KEY = os.getenv("TWELVE_DATA_API_KEY", "").strip()

BROKER_SYMBOL = "XAUUSD.s"
DATA_SYMBOL = "XAU/USD"

SCAN_SECONDS = max(300, int(os.getenv("SCAN_SECONDS", "900")))

# Кэш рыночных данных: 15 минут
MARKET_CACHE_SECONDS = max(
    300, int(os.getenv("MARKET_CACHE_SECONDS", "900"))
)

# Защита от частых обращений к API
API_MIN_INTERVAL = max(
    8, int(os.getenv("API_MIN_INTERVAL", "15"))
)

# При ошибке 429 не обращаемся снова минимум 10 минут
API_429_COOLDOWN = max(
    300, int(os.getenv("API_429_COOLDOWN", "600"))
)

STATE_FILE = os.getenv(
    "STATE_FILE", "/tmp/gold_ai_pro_state.json"
)

API_URL = "https://api.twelvedata.com/time_series"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s"
)

log = logging.getLogger("GOLD_AI_PRO")

HTTP = requests.Session()
HTTP.headers.update({
    "User-Agent": "GOLD-AI-PRO/11.2"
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
        "interval": "5min",
        "outputsize": 300,
        "max_age": 1200
    },
    "M15": {
        "interval": "15min",
        "outputsize": 300,
        "max_age": 2400
    },
    "H1": {
        "interval": "1h",
        "outputsize": 1000,
        "max_age": 7200
    }
}

NEWS_URL = (
    "https://news.google.com/rss/search?"
    "q=gold+OR+Federal+Reserve+OR+US+inflation+OR+NFP"
    "+when:1d&hl=en-US&gl=US&ceid=US:en"
)

UP_WORDS = [
    "dollar falls", "dollar weakens",
    "rate cut", "lower rates",
    "gold rises", "gold gains",
    "yields fall", "safe haven",
    "inflation cools", "weak jobs",
    "fed cuts", "bullish gold"
]

DOWN_WORDS = [
    "dollar rises", "dollar strengthens",
    "rate hike", "higher rates",
    "gold falls", "gold drops",
    "yields rise", "strong jobs",
    "inflation heats", "fed hikes",
    "bearish gold"
]

STATE_LOCK = threading.RLock()

# =========================================================
# MARKET CACHE
# =========================================================

MARKET_CACHE = {
    "data": None,
    "time": 0,
    "error": None
}

MARKET_LOCK = threading.Lock()

LAST_API_REQUEST = 0
API_LOCK = threading.Lock()

API_BLOCKED_UNTIL = 0


# =========================================================
# KEEP ALIVE SERVER
# =========================================================

class KeepAliveHandler(BaseHTTPRequestHandler):

    def do_GET(self):

        self.send_response(200)
        self.send_header("Content-Type", "text/plain")
        self.end_headers()

        self.wfile.write(
            b"GOLD AI PRO 11.2 ELITE IS ALIVE"
        )

    def do_HEAD(self):

        self.send_response(200)
        self.end_headers()

    def log_message(self, format, *args):
        return


def start_keep_alive_server():

    port = int(os.getenv("PORT", "10000"))

    try:

        server = ThreadingHTTPServer(
            ("0.0.0.0", port),
            KeepAliveHandler
        )

        thread = threading.Thread(
            target=server.serve_forever,
            daemon=True
        )

        thread.start()

        log.info("Keep-alive server on port %s", port)

    except Exception as e:

        log.warning(
            "Keep-alive server failed: %s", e
        )


# =========================================================
# STATE
# =========================================================

def load_state():

    try:

        with open(
            STATE_FILE,
            "r",
            encoding="utf-8"
        ) as f:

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


STATE = load_state()


def save_state():

    with STATE_LOCK:

        snapshot = json.dumps(
            STATE,
            ensure_ascii=False
        )

    try:

        temp = STATE_FILE + ".tmp"

        with open(
            temp,
            "w",
            encoding="utf-8"
        ) as f:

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
# API REQUEST CONTROL
# =========================================================

def controlled_api_get(params):

    global LAST_API_REQUEST
    global API_BLOCKED_UNTIL

    with API_LOCK:

        now = time.time()

        if now < API_BLOCKED_UNTIL:

            wait = int(API_BLOCKED_UNTIL - now)

            raise RuntimeError(
                f"API временно заблокирован после 429. "
                f"Повтор через {wait} сек."
            )

        delay = API_MIN_INTERVAL - (
            now - LAST_API_REQUEST
        )

        if delay > 0:

            time.sleep(delay)

        LAST_API_REQUEST = time.time()

        try:

            response = HTTP.get(
                API_URL,
                params=params,
                timeout=30
            )

        except requests.RequestException as e:

            raise RuntimeError(
                f"Ошибка соединения с API: {e}"
            )

        if response.status_code == 429:

            API_BLOCKED_UNTIL = (
                time.time() + API_429_COOLDOWN
            )

            log.error(
                "API 429. Cooldown %s seconds",
                API_429_COOLDOWN
            )

            raise RuntimeError(
                "Twelve Data 429: превышен лимит запросов. "
                f"Пауза {API_429_COOLDOWN // 60} минут."
            )

        if response.status_code >= 500:

            raise RuntimeError(
                f"Twelve Data серверная ошибка "
                f"{response.status_code}"
            )

        response.raise_for_status()

        try:

            payload = response.json()

        except ValueError:

            raise RuntimeError(
                "API вернул неправильный JSON"
            )

        if payload.get("status") == "error":

            message = str(
                payload.get("message", "API error")
            )

            if (
                "429" in message
                or "limit" in message.lower()
                or "too many" in message.lower()
            ):

                API_BLOCKED_UNTIL = (
                    time.time() + API_429_COOLDOWN
                )

            raise RuntimeError(
                "Twelve Data: " + message
            )

        return payload


# =========================================================
# MARKET DATA
# =========================================================

def fetch_candles(interval, outputsize):

    if not API_KEY:

        raise RuntimeError(
            "Нет TWELVE_DATA_API_KEY в Render Environment"
        )

    params = {
        "symbol": DATA_SYMBOL,
        "interval": interval,
        "outputsize": outputsize,
        "timezone": "UTC",
        "apikey": API_KEY
    }

    payload = controlled_api_get(params)

    values = payload.get("values")

    if not values:

        raise RuntimeError(
            f"{interval}: поставщик не вернул свечи"
        )

    candles = []

    for item in reversed(values):

        try:

            dt = datetime.fromisoformat(
                item["datetime"].replace(
                    "Z", "+00:00"
                )
            )

            if dt.tzinfo is None:

                dt = dt.replace(
                    tzinfo=timezone.utc
                )

            candle = {
                "time": int(dt.timestamp()),
                "open": float(item["open"]),
                "high": float(item["high"]),
                "low": float(item["low"]),
                "close": float(item["close"]),
                "volume": float(
                    item.get("volume") or 0
                )
            }

            if (
                candle["high"] < candle["low"]
                or candle["close"] <= 0
                or candle["open"] <= 0
            ):

                continue

            candles.append(candle)

        except (
            ValueError,
            KeyError,
            TypeError
        ):

            continue

    if len(candles) < 210:

        raise RuntimeError(
            f"{interval}: недостаточно свечей: "
            f"{len(candles)}"
        )

    log.info(
        "DATA OK | %s | %s | candles=%s",
        DATA_SYMBOL,
        interval,
        len(candles)
    )

    return candles


def download_market():

    result = {}

    for name, cfg in TIMEFRAMES.items():

        candles = fetch_candles(
            cfg["interval"],
            cfg["outputsize"]
        )

        age = time.time() - candles[-1]["time"]

        if age < -120:

            raise RuntimeError(
                f"{name}: неправильное время котировок"
            )

        if age > cfg["max_age"]:

            raise RuntimeError(
                f"{name}: устаревшие данные "
                f"({age / 60:.1f} минут)"
            )

        result[name] = candles

    return result


def get_market():

    now = time.time()

    # Проверка готового кэша
    with MARKET_LOCK:

        if MARKET_CACHE["data"] is not None:

            age = now - MARKET_CACHE["time"]

            if age < MARKET_CACHE_SECONDS:

                log.info(
                    "MARKET CACHE HIT | age=%s sec",
                    int(age)
                )

                return MARKET_CACHE["data"]

    # Один поток загружает данные.
    # Остальные ждут, не создавая повторных запросов.
    with MARKET_LOCK:

        now = time.time()

        if MARKET_CACHE["data"] is not None:

            age = now - MARKET_CACHE["time"]

            if age < MARKET_CACHE_SECONDS:

                return MARKET_CACHE["data"]

        try:

            log.info("MARKET CACHE MISS | downloading")

            data = download_market()

            MARKET_CACHE["data"] = data
            MARKET_CACHE["time"] = time.time()
            MARKET_CACHE["error"] = None

            log.info("MARKET DATA CACHE UPDATED")

            return data

        except Exception as e:

            MARKET_CACHE["error"] = str(e)

            log.exception(
                "MARKET DOWNLOAD ERROR"
            )

            raise


# =========================================================
# INDICATORS
# =========================================================

def ema(values, period):

    if len(values) < period:

        raise RuntimeError(
            "Недостаточно данных EMA"
        )

    alpha = 2 / (period + 1)

    result = [values[0]]

    for value in values[1:]:

        result.append(
            alpha * value
            + (1 - alpha) * result[-1]
        )

    return result


def rsi(values, period=14):

    if len(values) < period + 1:

        raise RuntimeError(
            "Недостаточно данных RSI"
        )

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
            abs(
                current["high"]
                - previous["close"]
            ),
            abs(
                current["low"]
                - previous["close"]
            )
        ))

    if len(values) < period:

        raise RuntimeError(
            "Недостаточно данных ATR"
        )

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

    closes = [
        x["close"] for x in closed
    ]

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

    score += (
        1 if rv > 55
        else -1 if rv < 45
        else 0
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
# H4 FROM H1
# =========================================================

def aggregate_h4(h1):

    buckets = {}

    for candle in h1:

        key = (
            candle["time"] // 14400
        ) * 14400

        if key not in buckets:

            buckets[key] = {
                "time": key,
                "open": candle["open"],
                "high": candle["high"],
                "low": candle["low"],
                "close": candle["close"],
                "volume": candle["volume"]
            }

        else:

            bucket = buckets[key]

            bucket["high"] = max(
                bucket["high"],
                candle["high"]
            )

            bucket["low"] = min(
                bucket["low"],
                candle["low"]
            )

            bucket["close"] = candle["close"]

            bucket["volume"] += candle["volume"]

    current = (
        int(time.time()) // 14400
    ) * 14400

    return [
        buckets[k]
        for k in sorted(buckets)
        if k < current
    ]


# =========================================================
# NEWS
# =========================================================

NEWS_CACHE = {
    "data": None,
    "time": 0
}

NEWS_LOCK = threading.Lock()

NEWS_CACHE_SECONDS = 900


def analyze_news():

    with NEWS_LOCK:

        if (
            NEWS_CACHE["data"] is not None
            and time.time() - NEWS_CACHE["time"]
            < NEWS_CACHE_SECONDS
        ):

            return NEWS_CACHE["data"]

        try:

            response = HTTP.get(
                NEWS_URL,
                timeout=20
            )

            response.raise_for_status()

            root = ET.fromstring(
                response.content
            )

            items = []

            for node in root.findall(
                ".//item"
            )[:12]:

                title = node.findtext(
                    "title", ""
                )

                if title:

                    items.append({
                        "title": title,
                        "date": node.findtext(
                            "pubDate", ""
                        ),
                        "link": node.findtext(
                            "link", ""
                        )
                    })

            up = 0
            down = 0

            for item in items:

                title = item["title"].lower()

                up += sum(
                    word in title
                    for word in UP_WORDS
                )

                down += sum(
                    word in title
                    for word in DOWN_WORDS
                )

            if up > down:

                bias = "ПОТЕНЦИАЛЬНО ВВЕРХ"

            elif down > up:

                bias = "ПОТЕНЦИАЛЬНО ВНИЗ"

            else:

                bias = "НЕЙТРАЛЬНО / СМЕШАННО"

            result = {
                "items": items,
                "bias": bias,
                "error": None
            }

            NEWS_CACHE["data"] = result
            NEWS_CACHE["time"] = time.time()

            return result

        except Exception as e:

            log.warning(
                "NEWS ERROR: %s", e
            )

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
        x["high"]
        for x in candles[-21:-1]
    )

    recent_low = min(
        x["low"]
        for x in candles[-21:-1]
    )

    movement = (
        last["close"] - previous["close"]
    )

    volatility = m5["atr"]

    if volatility <= 0:

        return None

    direction = None
    points = 0
    reasons = []

    if last["close"] > recent_high:

        direction = "UP"
        points += 2

        reasons.append(
            "Пробой локального максимума"
        )

    elif last["close"] < recent_low:

        direction = "DOWN"
        points += 2

        reasons.append(
            "Пробой локального минимума"
        )

    if abs(movement) >= volatility * 0.7:

        points += 1

        reasons.append(
            "Ускорение цены"
        )

        if direction is None:

            direction = (
                "UP" if movement > 0
                else "DOWN"
            )

    recent_ranges = [
        x["high"] - x["low"]
        for x in candles[-7:-1]
    ]

    old_ranges = [
        x["high"] - x["low"]
        for x in candles[-25:-7]
    ]

    if recent_ranges and old_ranges:

        recent_avg = (
            sum(recent_ranges)
            / len(recent_ranges)
        )

        old_avg = (
            sum(old_ranges)
            / len(old_ranges)
        )

        if recent_avg < old_avg * 0.8:

            points += 1

            reasons.append(
                "Сжатие волатильности"
            )

    if (
        direction == "UP"
        and m15["score"] > 0
    ):

        points += 1

        reasons.append(
            "Поддержка M15"
        )

    if (
        direction == "DOWN"
        and m15["score"] < 0
    ):

        points += 1

        reasons.append(
            "Поддержка M15"
        )

    if not direction or points < 3:

        return None

    return {
        "direction": direction,
        "points": points,
        "price": last["close"],
        "reasons": reasons
    }


# =========================================================
# MARKET ANALYSIS
# =========================================================

def analyze_market():

    try:

        raw = get_market()

        h4_candles = aggregate_h4(
            raw["H1"]
        )

        if len(h4_candles) < 200:

            raise RuntimeError(
                "Недостаточно истории H4: "
                f"{len(h4_candles)} свечей. "
                "Нужно минимум 200."
            )

        frames = {
            "M5": analyze_frame(
                raw["M5"]
            ),
            "M15": analyze_frame(
                raw["M15"]
            ),
            "H1": analyze_frame(
                raw["H1"]
            ),
            "H4": analyze_frame(
                h4_candles
            )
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

        sl = tp1 = tp2 = tp3 = None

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
            "impulse": detect_impulse(
                m5, m15
            ),
            "news": analyze_news(),
            "error": None
        }

    except Exception as e:

        log.exception(
            "MARKET ANALYSIS ERROR"
        )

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
            "🥇 GOLD AI PRO 11.2 ELITE\n"
            "━━━━━━━━━━━━━━━━━━\n"
            "🟡 WAIT — ОЖИДАНИЕ\n"
            "━━━━━━━━━━━━━━━━━━\n"
            "❌ НЕТ СВЕЖИХ ДАННЫХ\n"
            f"Причина: {r['error']}\n"
            "Сигнал по старой цене запрещён."
        )

    titles = {
        "BUY": "🟢 BUY — ПОКУПКА",
        "SELL": "🔴 SELL — ПРОДАЖА",
        "WAIT": "🟡 WAIT — ОЖИДАНИЕ"
    }

    lines = [
        "🥇 GOLD AI PRO 11.2 ELITE",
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
            f"Баллы {x['score']:+d}"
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
            "Недостаточно подтверждений. "
            "Ждём более сильного сигнала."
        )

    lines.extend([
        "━━━━━━━━━━━━━━━━━━",
        f"📰 ФОН НОВОСТЕЙ: {r['news']['bias']}",
        "📡 Источник: Twelve Data XAU/USD",
        f"🏦 Инструмент брокера: {BROKER_SYMBOL}",
        "⚠️ Цена поставщика может отличаться от брокера.",
        f"♻️ Кэш: {MARKET_CACHE_SECONDS // 60} мин."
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
            "🟡 ПОКА НЕТ ПОДТВЕРЖДЕНИЯ\n"
            "Сильного движения пока не обнаружено.\n"
            "Мониторинг продолжается."
        )

    title = (
        "🚀 ВОЗМОЖЕН ИМПУЛЬС ВВЕРХ"
        if imp["direction"] == "UP"
        else "🔻 ВОЗМОЖЕН ИМПУЛЬС ВНИЗ"
    )

    return (
        "🥇 GOLD AI PRO 11.2\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"{title}\n"
        f"💰 Цена: {imp['price']:.2f}\n"
        f"⚡ Сила признаков: {imp['points']}/5\n"
        "━━━━━━━━━━━━━━━━━━\n"
        "ПРИЧИНЫ:\n"
        + "\n".join(
            "• " + x
            for x in imp["reasons"]
        )
        + "\n━━━━━━━━━━━━━━━━━━\n"
        "⚠️ Возможное движение, не гарантия."
    )


# =========================================================
# NEWS FORMAT
# =========================================================

def format_news(n):

    if n["error"]:

        return (
            "📰 GOLD NEWS INTELLIGENCE\n"
            "Новости временно недоступны:\n"
            + n["error"]
        )

    lines = [
        "📰 GOLD NEWS INTELLIGENCE",
        "━━━━━━━━━━━━━━━━━━",
        "Фон: " + n["bias"],
        ""
    ]

    lines.extend(
        "• " + item["title"]
        for item in n["items"][:8]
    )

    if not n["items"]:

        lines.append(
            "Новых заголовков не найдено."
        )

    lines.append(
        "\n⚠️ Заголовки не гарантируют направление рынка."
    )

    return "\n".join(lines)


# =========================================================
# TRADE MANAGEMENT
# =========================================================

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
                + (
                    trade["entry"]
                    - trade["sl"]
                ) * 0.2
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
                - (
                    trade["sl"]
                    - trade["entry"]
                ) * 0.2
            )

            targets = [
                ("TP1", price <= trade["tp1"]),
                ("TP2", price <= trade["tp2"]),
                ("TP3", price <= trade["tp3"])
            ]

        if stopped:

            alerts.append(
                f"🛑 STOP LOSS достигнут. Цена: {price:.2f}"
            )

            STATE["active_trade"] = None

            changed = True

        else:

            if (
                near
                and "STOP_WARNING" not in trade["hit"]
            ):

                alerts.append(
                    "⚠️ Цена приближается к STOP LOSS."
                )

                trade["hit"].append(
                    "STOP_WARNING"
                )

                changed = True

            for label, reached in targets:

                if (
                    reached
                    and label not in trade["hit"]
                ):

                    alerts.append(
                        f"🎯 {label} достигнут. "
                        f"Цена: {price:.2f}"
                    )

                    trade["hit"].append(label)

                    changed = True

            if "TP3" in trade["hit"]:

                alerts.append(
                    "🏆 TP3 достигнут. "
                    "Сценарий завершён."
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

    await update.effective_message.reply_text(
        message,
        reply_markup=KEYBOARD
    )


# =========================================================
# START
# =========================================================

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):

    add_chat(
        update.effective_chat.id
    )

    await send(
        update,
        "🥇 GOLD AI PRO 11.2 ELITE\n"
        "━━━━━━━━━━━━━━━━━━\n"
        "✅ Мониторинг рынка\n"
        "✅ BUY / SELL / WAIT\n"
        "✅ M5 / M15 / H1 / H4\n"
        "✅ Анализ новостей\n"
        "✅ Детектор импульсов\n"
        "✅ Контроль SL / TP\n"
        "✅ Защита от 429\n"
        "✅ Общий кэш котировок\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"Инструмент: {BROKER_SYMBOL}\n"
        f"Источник данных: {DATA_SYMBOL}\n\n"
        "Выбери нужную команду."
    )


# =========================================================
# SIGNAL
# =========================================================

async def signal(update, context):

    add_chat(
        update.effective_chat.id
    )

    await send(
        update,
        "🔎 ПРОВЕРЯЮ РЫНОК..."
    )

    r = await asyncio.to_thread(
        analyze_market
    )

    await send(
        update,
        format_signal(r)
    )

    if (
        not r.get("error")
        and r["direction"] in ["BUY", "SELL"]
    ):

        with STATE_LOCK:

            active = STATE.get(
                "active_trade"
            )

        if not active:

            create_trade(r)


# =========================================================
# IMPULSE
# =========================================================

async def impulse(update, context):

    add_chat(
        update.effective_chat.id
    )

    await send(
        update,
        "🚀 ПРОВЕРЯЮ ИМПУЛЬС..."
    )

    r = await asyncio.to_thread(
        analyze_market
    )

    if r.get("error"):

        await send(
            update,
            format_signal(r)
        )

    else:

        await send(
            update,
            format_impulse(
                r["impulse"]
            )
        )


# =========================================================
# NEWS
# =========================================================

async def news(update, context):

    add_chat(
        update.effective_chat.id
    )

    await send(
        update,
        "📰 АНАЛИЗИРУЮ НОВОСТИ..."
    )

    n = await asyncio.to_thread(
        analyze_news
    )

    await send(
        update,
        format_news(n)
    )


# =========================================================
# TRADE STATUS
# =========================================================

async def trade_status(update, context):

    add_chat(
        update.effective_chat.id
    )

    with STATE_LOCK:

        t = STATE.get(
            "active_trade"
        )

        if t:

            t = dict(t)

            t["hit"] = list(
                t.get("hit", [])
            )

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
        + (
            ", ".join(t["hit"])
            or "нет"
        )
    )


# =========================================================
# STATUS
# =========================================================

async def status(update, context):

    add_chat(
        update.effective_chat.id
    )

    cache_age = (
        int(time.time() - MARKET_CACHE["time"])
        if MARKET_CACHE["data"] is not None
        else -1
    )

    if cache_age >= 0:

        cache_status = (
            f"Кэш котировок: {cache_age} сек."
        )

    else:

        cache_status = (
            "Кэш котировок: ещё не загружен"
        )

    await send(
        update,
        "🥇 GOLD AI PRO 11.2 ELITE\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"Инструмент: {BROKER_SYMBOL}\n"
        f"Источник: {DATA_SYMBOL}\n"
        f"Проверка: {SCAN_SECONDS} секунд\n"
        f"Кэш: {MARKET_CACHE_SECONDS} секунд\n"
        f"API пауза: {API_MIN_INTERVAL} секунд\n"
        f"{cache_status}\n"
        "Таймфреймы: M5/M15/H1/H4\n"
        "Новости: Google News RSS\n"
        "Импульсы: включены\n"
        "Контроль SL/TP: включён\n"
        "Сигналы по старой цене: запрещены."
    )


# =========================================================
# BUTTON ROUTER
# =========================================================

async def text_handler(update, context):

    text = (
        update.message.text or ""
    ).strip()

    routes = {
        "📊 СИГНАЛ": signal,
        "🚀 ИМПУЛЬС": impulse,
        "📰 НОВОСТИ": news,
        "🛡️ МОЯ СДЕЛКА": trade_status,
        "ℹ️ СТАТУС": status
    }

    handler = routes.get(text)

    if handler:

        await handler(
            update, context
        )


# =========================================================
# AUTO MONITORING
# =========================================================

async def auto_scan(context):

    with STATE_LOCK:

        subscribers = list(
            STATE["subscribers"]
        )

    if not subscribers:

        return

    r = await asyncio.to_thread(
        analyze_market
    )

    if r.get("error"):

        log.warning(
            "NO FRESH MARKET DATA: %s",
            r["error"]
        )

        return

    now = time.time()

    messages = []

    if r["direction"] in ["BUY", "SELL"]:

        with STATE_LOCK:

            should_send = (
                STATE["last_signal"]
                != r["direction"]
                or now - STATE["last_signal_time"]
                > 3600
            )

            if should_send:

                STATE["last_signal"] = (
                    r["direction"]
                )

                STATE["last_signal_time"] = now

                no_trade = not STATE.get(
                    "active_trade"
                )

            else:

                no_trade = False

        if should_send:

            messages.append(
                format_signal(r)
            )

            if no_trade:

                create_trade(r)

    imp = r["impulse"]

    if imp:

        with STATE_LOCK:

            key = imp["direction"]

            should_send_impulse = (
                STATE["last_impulse"] != key
                or now - STATE["last_impulse_time"]
                > 1800
            )

            if should_send_impulse:

                STATE["last_impulse"] = key

                STATE["last_impulse_time"] = now

        if should_send_impulse:

            messages.append(
                format_impulse(imp)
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


# =========================================================
# ERROR HANDLER
# =========================================================

async def error_handler(update, context):

    log.error(
        "TELEGRAM ERROR",
        exc_info=context.error
    )

    if (
        update
        and update.effective_message
    ):

        try:

            await update.effective_message.reply_text(
                "⚠️ Ошибка Telegram. "
                "Подробности в Render Logs."
            )

        except Exception:

            pass


# =========================================================
# MAIN
# =========================================================

def main():

    start_keep_alive_server()

    if not BOT_TOKEN:

        raise RuntimeError(
            "Добавь BOT_TOKEN в Render Environment"
        )

    if not API_KEY:

        raise RuntimeError(
            "Добавь TWELVE_DATA_API_KEY "
            "в Render Environment"
        )

    log.info(
        "==================================="
    )

    log.info(
        "GOLD AI PRO 11.2 ELITE STARTING"
    )

    log.info(
        "Broker instrument: %s",
        BROKER_SYMBOL
    )

    log.info(
        "Data symbol: %s",
        DATA_SYMBOL
    )

    log.info(
        "Scan interval: %s",
        SCAN_SECONDS
    )

    log.info(
        "Market cache: %s",
        MARKET_CACHE_SECONDS
    )

    log.info(
        "API minimum interval: %s",
        API_MIN_INTERVAL
    )

    log.info(
        "==================================="
    )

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

    app.add_error_handler(
        error_handler
    )

    app.job_queue.run_repeating(
        auto_scan,
        interval=SCAN_SECONDS,
        first=60,
        name="gold_monitor"
    )

    log.info(
        "Telegram polling starting"
    )

    app.run_polling(
        drop_pending_updates=True,
        stop_signals=None
    )


if __name__ == "__main__":

    main()
