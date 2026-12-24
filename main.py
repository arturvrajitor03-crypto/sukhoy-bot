#!/usr/bin/env python3
# ============================================================
# GOLD AI PRO SUPER 28.3
# FREE TELEGRAM GOLD ANALYZER
# BUY / SELL / WAIT
# M5 + M15 + H1
# Entry / SL / TP1 / TP2 / TP3
# Auto scan / News / Trend / Impulse / Statistics
# Channel publishing + channel diagnostics
# ============================================================

import os
import json
import time
import threading
import logging
import xml.etree.ElementTree as ET

from pathlib import Path
from datetime import datetime
from collections import Counter

import requests
import numpy as np
import pandas as pd

# ============================================================
# CONFIG
# ============================================================

VERSION = "GOLD AI PRO SUPER 28.3"

TOKEN = (
    os.environ.get("BOT_TOKEN")
    or os.environ.get("TELEGRAM_BOT_TOKEN")
    or os.environ.get("TELEGRAM_TOKEN")
    or ""
)

API = f"https://api.telegram.org/bot{TOKEN}"

LOT = float(os.environ.get("LOT", "0.01"))

SCAN_SECONDS = 60
MIN_SIGNAL_GAP = 1800
MAX_SIGNALS_DAY = 5
MAX_LOSSES_DAY = 3

MIN_ADX = 16
MIN_SCORE = 4

ATR_SL = 1.5
ATR_TP1 = 1.0
ATR_TP2 = 2.0
ATR_TP3 = 3.0

MAX_DATA_AGE = 35

# Channel username or numeric ID.
# Render Environment CHANNEL_ID can override this.
CHANNEL_ID = (
    os.environ.get("CHANNEL_ID")
    or os.environ.get("TELEGRAM_CHANNEL_ID")
    or "@suhoy_xauusd"
).strip()

# Optional: set CHANNEL_TEST_ON_START=1 in Render to post a startup test.
CHANNEL_TEST_ON_START = (
    os.environ.get("CHANNEL_TEST_ON_START", "1").strip() == "1"
)

BASE = Path(__file__).resolve().parent
SUBS = BASE / "subs.json"
STATE = BASE / "open_state.json"
ASSETS = BASE / "assets"

# Yahoo GC=F is NOT broker XAUUSD.s
SOURCE = "Bybit XAUUSD.s (пересчёт)"

# ============================================================
# KEYBOARD
# ============================================================

KEYS = {
    "keyboard": [
        [
            {"text": "📊 СИГНАЛ"},
            {"text": "🚀 ИМПУЛЬС"}
        ],
        [
            {"text": "💰 ЦЕНА"},
            {"text": "📡 СТАТУС"}
        ],
        [
            {"text": "📰 НОВОСТИ"},
            {"text": "🔄 ТРЕНД"}
        ],
        [
            {"text": "❓ ПОЧЕМУ НЕТ СИГНАЛА"},
            {"text": "📈 СТАТИСТИКА"}
        ]
    ],
    "resize_keyboard": True
}

# ============================================================
# STATE
# ============================================================

OPEN = {}
JOURNAL = []

LOSS = {
    "streak": 0,
    "day": None,
    "signals": 0,
    "wins": 0,
    "losses": 0
}

SIGNALS_TODAY = 0
LAST_SIGNAL = 0
SEEN = set()

LOCK = threading.RLock()
CHANNEL_LOCK = threading.RLock()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s"
)

log = logging.getLogger("GOLD_AI")

# ============================================================
# TELEGRAM
# ============================================================

def tg(method, **kw):
    r = requests.post(
        API + "/" + method,
        json=kw,
        timeout=35
    )
    r.raise_for_status()
    data = r.json()

    if not data.get("ok"):
        raise RuntimeError(str(data))

    return data


def send(chat, text):
    try:
        tg(
            "sendMessage",
            chat_id=chat,
            text=text,
            reply_markup=KEYS
        )
    except Exception as e:
        log.error("Telegram send to %s: %s", chat, e)


def photo(chat, path, caption):
    try:
        with open(path, "rb") as f:
            r = requests.post(
                API + "/sendPhoto",
                data={
                    "chat_id": chat,
                    "caption": caption,
                    "reply_markup": json.dumps(KEYS)
                },
                files={"photo": f},
                timeout=60
            )
            r.raise_for_status()

            data = r.json()
            if not data.get("ok"):
                raise RuntimeError(r.text)

    except Exception as e:
        log.error("Photo send to %s: %s", chat, e)
        send(chat, caption)


def channel_send(text, path=None):
    """
    Send one message/photo to configured Telegram channel.
    Logs Telegram's full response/error to Render Logs.
    Does not attach reply keyboard to channel posts.
    """
    if not CHANNEL_ID:
        log.error("CHANNEL SEND SKIPPED: CHANNEL_ID empty")
        return False

    with CHANNEL_LOCK:
        try:
            if path and Path(str(path)).exists():
                with open(path, "rb") as f:
                    r = requests.post(
                        API + "/sendPhoto",
                        data={
                            "chat_id": CHANNEL_ID,
                            "caption": text
                        },
                        files={"photo": f},
                        timeout=60
                    )
            else:
                r = requests.post(
                    API + "/sendMessage",
                    json={
                        "chat_id": CHANNEL_ID,
                        "text": text
                    },
                    timeout=40
                )

            log.info(
                "CHANNEL TELEGRAM RESPONSE code=%s body=%s",
                r.status_code,
                r.text[:1200]
            )

            r.raise_for_status()
            data = r.json()

            if not data.get("ok"):
                log.error("CHANNEL TELEGRAM API ERROR: %s", data)
                return False

            log.info("CHANNEL POST SUCCESS: %s", CHANNEL_ID)
            return True

        except Exception as e:
            log.exception("CHANNEL SEND ERROR to %s: %s", CHANNEL_ID, e)
            return False


def channel_test():
    if not CHANNEL_ID:
        log.error("CHANNEL TEST FAILED: CHANNEL_ID empty")
        return False

    message = (
        f"🟢 {VERSION}\n\n"
        "Тест публикации в канал.\n"
        "Если это сообщение появилось, бот имеет право публиковать посты.\n\n"
        f"Канал: {CHANNEL_ID}\n"
        f"Время: {datetime.now().astimezone().strftime('%Y-%m-%d %H:%M:%S %Z')}"
    )

    ok = channel_send(message)
    if ok:
        log.info("CHANNEL TEST OK")
    else:
        log.error("CHANNEL TEST FAILED; check bot admin/post permission and channel ID")
    return ok


def send_signal_to_chat_and_channel(chats, text, pic=None):
    """
    Publish signal to existing subscribers and also to channel.
    Channel is sent once separately, not added to subs.json.
    """
    for chat in chats:
        if pic:
            photo(chat, pic, text)
        else:
            send(chat, text)

    channel_send(text, pic)


def subs():
    try:
        return set(json.loads(SUBS.read_text()))
    except Exception:
        return set()


def save_subs(s):
    try:
        SUBS.write_text(
            json.dumps(sorted(s), ensure_ascii=False)
        )
    except Exception as e:
        log.error("Save subscribers: %s", e)


# ============================================================
# SAVE / RESTORE
# ============================================================

def save_state():
    try:
        data = {
            "open": OPEN,
            "journal": JOURNAL[-1000:],
            "loss": LOSS,
            "signals_today": SIGNALS_TODAY,
            "last_signal": LAST_SIGNAL
        }

        STATE.write_text(
            json.dumps(data, ensure_ascii=False)
        )

    except Exception as e:
        log.error("State save: %s", e)


def load_state():
    global SIGNALS_TODAY, LAST_SIGNAL

    try:
        data = json.loads(STATE.read_text())

        OPEN.update(data.get("open") or {})
        JOURNAL.extend(data.get("journal") or [])
        LOSS.update(data.get("loss") or {})

        SIGNALS_TODAY = int(data.get("signals_today", 0))
        LAST_SIGNAL = float(data.get("last_signal", 0))

    except Exception:
        pass


# ============================================================
# MARKET DATA
# Yahoo GC=F candles
# NOT EXACT BROKER XAUUSD.s
# ============================================================

def fetch():
    # --- DATA FIX ONLY: if Yahoo GC=F is frozen, use Binance PAXG 5m candles ---
    df = None
    try:
        url = (
            "https://query1.finance.yahoo.com/"
            "v8/finance/chart/GC%3DF"
        )
        r = requests.get(
            url,
            params={"interval": "5m", "range": "5d"},
            headers={"User-Agent": "Mozilla/5.0"},
            timeout=30
        )
        r.raise_for_status()
        data = r.json()
        result = data["chart"]["result"][0]
        q = result["indicators"]["quote"][0]
        cand = pd.DataFrame({
            "ts": pd.to_datetime(result["timestamp"], unit="s", utc=True),
            "open": q["open"],
            "high": q["high"],
            "low": q["low"],
            "close": q["close"],
            "volume": q.get("volume")
        }).dropna(subset=["open", "high", "low", "close"]).reset_index(drop=True)
        age = (pd.Timestamp.now(tz="UTC") - cand.ts.iloc[-2]).total_seconds() / 60
        if age <= 20:
            df = cand
        else:
            log.warning("Yahoo GC=F frozen %.1f min, switching to Binance PAXG", age)
    except Exception as e:
        log.warning("Yahoo fetch failed, switching to Binance PAXG: %s", e)
    if df is None:
        r = requests.get(
            "https://data-api.binance.vision/api/v3/klines",
            params={"symbol": "PAXGUSDT", "interval": "5m", "limit": 1000},
            timeout=30
        )
        r.raise_for_status()
        rows = r.json()
        df = pd.DataFrame({
            "ts": pd.to_datetime([x[0] for x in rows], unit="ms", utc=True),
            "open": [float(x[1]) for x in rows],
            "high": [float(x[2]) for x in rows],
            "low": [float(x[3]) for x in rows],
            "close": [float(x[4]) for x in rows],
            "volume": [float(x[5]) for x in rows]
        }).reset_index(drop=True)

    if len(df) < 200:
        raise RuntimeError("Недостаточно свечей")

    # EMA
    for n in (20, 50, 200):
        df[f"ema{n}"] = df.close.ewm(
            span=n,
            adjust=False
        ).mean()

    # RSI
    delta = df.close.diff()

    up = delta.clip(lower=0).ewm(
        alpha=1/14,
        adjust=False
    ).mean()

    down = (-delta.clip(upper=0)).ewm(
        alpha=1/14,
        adjust=False
    ).mean()

    rs = up / down.replace(0, np.nan)

    df["rsi"] = 100 - 100 / (1 + rs)

    # ATR
    tr = pd.concat([
        df.high - df.low,
        (df.high - df.close.shift()).abs(),
        (df.low - df.close.shift()).abs()
    ], axis=1).max(axis=1)

    df["atr"] = tr.ewm(
        alpha=1/14,
        adjust=False
    ).mean()

    # MACD
    e12 = df.close.ewm(
        span=12,
        adjust=False
    ).mean()

    e26 = df.close.ewm(
        span=26,
        adjust=False
    ).mean()

    df["macd"] = e12 - e26

    df["macd_signal"] = df.macd.ewm(
        span=9,
        adjust=False
    ).mean()

    # M15 candles
    m15 = df.set_index("ts").resample("15min").agg({
        "open": "first",
        "high": "max",
        "low": "min",
        "close": "last"
    }).dropna().reset_index()

    m15["ema50"] = m15.close.ewm(
        span=50,
        adjust=False
    ).mean()

    m15["ema200"] = m15.close.ewm(
        span=200,
        adjust=False
    ).mean()

    m15["slope"] = m15.ema50 - m15.ema50.shift(3)

    # ADX
    plus = m15.high.diff()
    minus = -m15.low.diff()

    plus_dm = np.where(
        (plus > minus) & (plus > 0),
        plus,
        0
    )

    minus_dm = np.where(
        (minus > plus) & (minus > 0),
        minus,
        0
    )

    trm = pd.concat([
        m15.high - m15.low,
        (m15.high - m15.close.shift()).abs(),
        (m15.low - m15.close.shift()).abs()
    ], axis=1).max(axis=1)

    atrm = trm.ewm(
        alpha=1/14,
        adjust=False
    ).mean()

    pdi = 100 * pd.Series(plus_dm, index=m15.index).ewm(
        alpha=1/14,
        adjust=False
    ).mean() / atrm

    mdi = 100 * pd.Series(minus_dm, index=m15.index).ewm(
        alpha=1/14,
        adjust=False
    ).mean() / atrm

    dx = 100 * abs(pdi - mdi) / (pdi + mdi).replace(
        0,
        np.nan
    )

    m15["adx"] = dx.ewm(
        alpha=1/14,
        adjust=False
    ).mean()

    m15["valid"] = m15.ts + pd.Timedelta(minutes=15)

    # H1 candles
    h1 = df.set_index("ts").resample("60min").agg({
        "open": "first",
        "high": "max",
        "low": "min",
        "close": "last"
    }).dropna().reset_index()

    h1["ema50"] = h1.close.ewm(
        span=50,
        adjust=False
    ).mean()

    h1["ema200"] = h1.close.ewm(
        span=200,
        adjust=False
    ).mean()

    h1["valid"] = h1.ts + pd.Timedelta(hours=1)

    df = pd.merge_asof(
        df,
        m15[[
            "valid", "close", "ema50", "ema200", "slope", "adx"
        ]].rename(columns={
            "close": "m15",
            "ema50": "m15_ema50",
            "ema200": "m15_ema200"
        }),
        left_on="ts",
        right_on="valid",
        direction="backward"
    )

    df = pd.merge_asof(
        df,
        h1[[
            "valid", "close", "ema50", "ema200"
        ]].rename(columns={
            "close": "h1",
            "ema50": "h1_ema50",
            "ema200": "h1_ema200"
        }),
        left_on="ts",
        right_on="valid",
        direction="backward"
    )

    return df



# --- PRICE FIX ONLY: convert GC=F prices to Bybit XAUUSD.s ---
def price_offset(df):
    spot = float(requests.get("https://api.gold-api.com/price/XAU", timeout=15).json()["price"])
    return float(df.close.iloc[-1]) - spot
def bybit(df, x):
    return x - price_offset(df)

# ============================================================
# DATA CHECK
# ============================================================

def check_data(df):
    if df is None or len(df) < 200:
        raise RuntimeError("Недостаточно свечей")

    i = len(df) - 2
    r = df.iloc[i]

    age = (
        pd.Timestamp.now(tz="UTC") - r.ts
    ).total_seconds() / 60

    if age < -1:
        raise RuntimeError("Некорректное время свечи")

    if age > MAX_DATA_AGE:
        raise RuntimeError(
            f"Устаревшие данные: {age:.1f} минут"
        )

    for name in (
        "close", "atr", "rsi", "adx",
        "ema20", "ema50", "m15", "h1"
    ):
        if pd.isna(r[name]):
            raise RuntimeError(
                f"Нет значения индикатора {name}"
            )

    if r.close <= 0 or r.atr <= 0:
        raise RuntimeError("Некорректная цена или ATR")

    return i


# ============================================================
# SIGNAL SCORE
# ============================================================

def scores(df, i):
    r = df.iloc[i]

    buy = 0
    sell = 0

    if r.m15 > r.m15_ema50:
        buy += 1

    if r.h1 > r.h1_ema50:
        buy += 1

    if r.close > r.ema20:
        buy += 1

    if r.ema20 > r.ema50:
        buy += 1

    if r.rsi > 55:
        buy += 1

    if r.macd > r.macd_signal:
        buy += 1

    if r.slope > 0:
        buy += 1

    if r.m15 < r.m15_ema50:
        sell += 1

    if r.h1 < r.h1_ema50:
        sell += 1

    if r.close < r.ema20:
        sell += 1

    if r.ema20 < r.ema50:
        sell += 1

    if r.rsi < 45:
        sell += 1

    if r.macd < r.macd_signal:
        sell += 1

    if r.slope < 0:
        sell += 1

    return buy, sell


def pick(df, i):
    r = df.iloc[i]

    if pd.isna(r.adx) or pd.isna(r.atr):
        return None

    if r.adx < MIN_ADX:
        return None

    buy, sell = scores(df, i)

    if buy >= MIN_SCORE and buy > sell:
        if 50 <= r.rsi <= 75:
            return "BUY"

    if sell >= MIN_SCORE and sell > buy:
        if 25 <= r.rsi <= 50:
            return "SELL"

    return None


# ============================================================
# LEVELS
# ============================================================

def levels(df, i, side, entry):
    r = df.iloc[i]

    s = 1 if side == "BUY" else -1

    risk = max(
        ATR_SL * float(r.atr),
        0.5
    )

    sl = entry - s * risk
    tp1 = entry + s * risk * ATR_TP1
    tp2 = entry + s * risk * ATR_TP2
    tp3 = entry + s * risk * ATR_TP3

    return sl, tp1, tp2, tp3, risk


# ============================================================
# SIGNAL CARD
# ============================================================

def card(df, i, side, entry):
    from PIL import Image, ImageDraw, ImageFont

    image_name = (
        "IMG-20261221-WA3088.jpg"
        if side == "BUY"
        else "IMG-20261221-WA7728.jpg"
    )

    art_path = ASSETS / image_name

    sl, tp1, tp2, tp3, risk = levels(
        df, i, side, entry
    )
    off = price_offset(df)
    entry, sl, tp1, tp2, tp3 = entry-off, sl-off, tp1-off, tp2-off, tp3-off

    def font(size):
        try:
            return ImageFont.truetype(
                "/usr/share/fonts/truetype/dejavu/DejaVuSerif-Bold.ttf",
                size
            )
        except Exception:
            return ImageFont.load_default()

    if art_path.exists():
        a = Image.open(art_path).convert("RGB")
        a.thumbnail((1080, 1080))

        img = Image.new("RGB", (1080, 1750), (0, 0, 0))

        img.paste(
            a,
            ((1080 - a.width) // 2, 0)
        )

        d = ImageDraw.Draw(img)

        def c(y, t, size, fill):
            d.text(
                (540, y),
                t,
                font=font(size),
                fill=fill,
                anchor="mm",
                stroke_width=3,
                stroke_fill=(0, 0, 0)
            )

        c(1160, f"{side} · ВХОД {entry:.2f}", 78, (212, 175, 55))
        c(1270, f"SL {sl:.2f}", 72, (255, 90, 90))
        c(1380, f"TP1 {tp1:.2f}", 72, (120, 255, 170))
        c(1490, f"TP2 {tp2:.2f}", 72, (120, 255, 170))
        c(1600, f"TP3 {tp3:.2f}", 72, (120, 255, 170))

        path = BASE / "signal_card.png"
        img.save(path)
        return path

    W, H = 1000, 1400

    img = Image.new("RGB", (W, H), (5, 5, 8))
    d = ImageDraw.Draw(img)

    gold = (212, 175, 55)
    accent = (46, 204, 113) if side == "BUY" else (255, 64, 64)

    def center(y, text, size, fill):
        d.text(
            (W / 2, y),
            text,
            font=font(size),
            fill=fill,
            anchor="mm"
        )

    for inset, wdt in [(24, 6), (48, 2), (70, 1)]:
        d.rectangle(
            [inset, inset, W - inset, H - inset],
            outline=gold,
            width=wdt
        )

    center(270, VERSION, 58, gold)
    center(370, side, 84, accent)
    center(540, f"ВХОД {entry:.2f}", 62, gold)
    center(650, f"SL {sl:.2f}", 62, (255, 100, 100))
    center(760, f"TP1 {tp1:.2f}", 62, (120, 255, 170))
    center(870, f"TP2 {tp2:.2f}", 62, (120, 255, 170))
    center(980, f"TP3 {tp3:.2f}", 62, (120, 255, 170))

    path = BASE / "signal_card.png"
    img.save(path)
    return path


def caption(df, i, side, entry):
    sl, tp1, tp2, tp3, risk = levels(
        df, i, side, entry
    )

    r = df.iloc[i]
    off = price_offset(df)
    entry, sl, tp1, tp2, tp3 = entry-off, sl-off, tp1-off, tp2-off, tp3-off

    return (
        f"{'🟢' if side == 'BUY' else '🔴'} "
        f"{side} XAUUSD.s\n\n"
        f"Вход: {entry:.2f}\n"
        f"SL: {sl:.2f}\n"
        f"TP1: {tp1:.2f}\n"
        f"TP2: {tp2:.2f}\n"
        f"TP3: {tp3:.2f}\n\n"
        f"ADX: {r.adx:.1f}\n"
        f"RSI: {r.rsi:.1f}\n"
        f"ATR: {r.atr:.2f}\n\n"
        f"Лот: {LOT:.2f}\n"
        f"Источник: {SOURCE}\n\n"
        "Цены под Bybit XAUUSD.s.\n"
        "Это аналитический сигнал, не исполненная сделка."
    )



# --- PICTURES ONLY: TP1/TP2/TP3/SL cards with Artur's images ---
EVENT_ART = {
    "TP1": ("IMG-20261221-WA3370.jpg", "ПЕРВЫЙ ТЕЙК ДОСТИГНУТ"),
    "TP2": ("IMG-20261221-WA7383.jpg", "ВТОРОЙ ТЕЙК ДОСТИГНУТ"),
    "TP3": ("IMG-20261221-WA2169.jpg", "ТРЕТИЙ ТЕЙК ДОСТИГНУТ"),
    "SL": ("IMG-20261221-WA6115.jpg", "СТОП-ЛОСС"),
}

def event_card(event, side, price, entry):
    from PIL import Image, ImageDraw, ImageFont
    name, title = EVENT_ART[event]
    src = ASSETS / name
    img = Image.new("RGB", (1080, 1600), (0, 0, 0))
    if src.exists():
        a = Image.open(src).convert("RGB")
        if a.size == (1080, 1600):
            a = a.crop((0, 0, 1080, 1080))
        a.thumbnail((1080, 1080))
        img.paste(a, ((1080 - a.width) // 2, 0))
    d = ImageDraw.Draw(img)
    def font(size):
        try:
            return ImageFont.truetype(
                "/usr/share/fonts/truetype/dejavu/DejaVuSerif-Bold.ttf", size)
        except Exception:
            return ImageFont.load_default()
    def center(y, text, size, fill):
        d.text((540, y), text, font=font(size), fill=fill, anchor="mm",
               stroke_width=3, stroke_fill=(0, 0, 0))
    words = title.split()
    if len(words) >= 3:
        center(1180, " ".join(words[:2]), 92, (212, 175, 55))
        center(1295, " ".join(words[2:]), 92, (212, 175, 55))
    else:
        center(1230, title, 110, (255, 80, 80))
    center(1430, f"{side} · {price:.2f}", 84, (212, 175, 55))
    center(1530, f"Вход был: {entry:.2f}", 48, (245, 230, 190))
    path = BASE / "event_card.png"
    img.save(path)
    return path

# ============================================================
# NEWS
# ============================================================

NEWS_FEEDS = [
    "https://www.forexlive.com/feed/news",
    "https://feeds.marketwatch.com/marketwatch/topstories/",
    "https://www.federalreserve.gov/feeds/press_all.xml"
]

NEWS_WORDS = (
    "gold", "fed", "federal reserve", "cpi",
    "inflation", "jobs report", "nonfarm",
    "payroll", "interest rate", "powell",
    "dollar", "treasury", "fomc", "gdp",
    "pce", "unemployment"
)


def fetch_news(limit=10):
    items = []

    for url in NEWS_FEEDS:
        try:
            r = requests.get(
                url,
                headers={"User-Agent": "Mozilla/5.0"},
                timeout=15
            )

            r.raise_for_status()
            root = ET.fromstring(r.content)

            for item in root.iter():
                title = (item.findtext("title") or "").strip()
                low = title.lower()

                if title and any(w in low for w in NEWS_WORDS):
                    items.append(title)

        except Exception as e:
            log.warning("News feed failed: %s", e)

    out = []
    seen = set()

    for title in items:
        if title not in seen:
            seen.add(title)
            out.append(title)

    return out[:limit]


def news_text():
    items = fetch_news()

    if not items:
        return "📰 Важных новостей не найдено."

    return (
        "📰 НОВОСТИ ЗОЛОТА\n\n"
        + "\n".join("• " + x for x in items)
    )


# ============================================================
# TREND
# ============================================================

def trend_text(df):
    i = len(df) - 2
    r = df.iloc[i]

    side = (
        "ВВЕРХ 🟢"
        if r.m15 > r.m15_ema50
        else "ВНИЗ 🔴"
    )

    buy, sell = scores(df, i)

    return (
        f"🔄 ТРЕНД M15: {side}\n\n"
        f"Цена Bybit: {bybit(df, r.close):.2f}\n"
        f"ADX: {r.adx:.1f}\n"
        f"RSI: {r.rsi:.1f}\n\n"
        f"BUY: {buy}/7\n"
        f"SELL: {sell}/7\n\n"
        f"Источник: {SOURCE}"
    )


# ============================================================
# WHY NO SIGNAL
# ============================================================

def why_text(df):
    i = len(df) - 2
    r = df.iloc[i]

    buy, sell = scores(df, i)
    reasons = []

    if r.adx < MIN_ADX:
        reasons.append("ADX ниже минимума")

    if buy < MIN_SCORE and sell < MIN_SCORE:
        reasons.append(f"Недостаточно подтверждений: нужно {MIN_SCORE}, BUY={buy}, SELL={sell}")

    if buy == sell:
        reasons.append("Нет преимущества направления")

    if buy >= MIN_SCORE and buy > sell and not (50 <= r.rsi <= 75):
        reasons.append(f"BUY заблокирован фильтром RSI ({r.rsi:.1f}; допустимо 50–75)")

    if sell >= MIN_SCORE and sell > buy and not (25 <= r.rsi <= 50):
        reasons.append(f"SELL заблокирован фильтром RSI ({r.rsi:.1f}; допустимо 25–50)")

    if not reasons:
        reasons.append("Нет чистого входа")

    return (
        "❓ ПОЧЕМУ НЕТ СИГНАЛА\n\n"
        f"Цена Bybit: {bybit(df, r.close):.2f}\n"
        f"ADX: {r.adx:.1f}\n"
        f"RSI: {r.rsi:.1f}\n"
        f"BUY: {buy}/7\n"
        f"SELL: {sell}/7\n\n"
        + "\n".join("• " + x for x in reasons)
    )


# ============================================================
# SIGNAL CHECK
# Manual signal request sends result to requester and channel.
# ============================================================

def check(chat):
    try:
        df = fetch()
        i = check_data(df)

        side = pick(df, i)

        if not side:
            text = why_text(df)
            send(chat, text)
            channel_send(
                "📊 РУЧНОЙ ЗАПРОС СИГНАЛА\n\n"
                + text
            )
            return

        entry = float(df.close.iloc[i])

        text = caption(df, i, side, entry)
        pic = card(df, i, side, entry)

        photo(chat, pic, text)
        channel_send(text, pic)

    except Exception as e:
        log.error("Signal error: %s", e)

        text = (
            "⚠️ ОШИБКА ДАННЫХ\n\n"
            f"Причина: {str(e)[:500]}\n\n"
            "Сигнала нет."
        )
        send(chat, text)


# ============================================================
# IMPULSE
# ============================================================

def impulse_text(df):
    i = len(df) - 2
    r = df.iloc[i]

    body = abs(r.close - r.open)
    atr = r.atr

    if atr <= 0:
        return "🚀 Импульс не определён."

    strength = body / atr

    if strength >= 1.5:
        direction = (
            "ВВЕРХ 🟢"
            if r.close > r.open
            else "ВНИЗ 🔴"
        )

        return (
            "🚀 СИЛЬНЫЙ ИМПУЛЬС\n\n"
            f"Направление: {direction}\n"
            f"Сила: {strength:.2f} ATR\n"
            f"Цена GC=F: {r.close:.2f}\n\n"
            "⚠️ Не входить вслепую после длинной свечи.\n"
            f"Источник: {SOURCE}"
        )

    return (
        "🚀 СИЛЬНОГО ИМПУЛЬСА НЕТ\n\n"
        f"Сила: {strength:.2f} ATR\n"
        f"Цена Bybit: {bybit(df, r.close):.2f}"
    )


# ============================================================
# TP MONITOR
# Conservative candle handling:
# if SL and TP touch in the same candle, SL is counted first.
# TP/SL events go to subscribers and channel.
# ============================================================

def check_tp(chats):
    global OPEN

    with LOCK:
        if not OPEN:
            return

        trade = dict(OPEN)

    try:
        df = fetch()
        i = check_data(df)
        r = df.iloc[i]

        side = trade["side"]

        s = 1 if side == "BUY" else -1

        events = []
        done = False

        stop = (
            r.low <= trade["sl"]
            if s == 1
            else r.high >= trade["sl"]
        )

        targets = [
            ("tp1", "TP1"),
            ("tp2", "TP2"),
            ("tp3", "TP3")
        ]

        if stop:
            events.append("SL")
            done = True

        else:
            for name, label in targets:
                if name in trade["hit"]:
                    continue

                target = trade[name]

                hit = (
                    r.high >= target
                    if s == 1
                    else r.low <= target
                )

                if hit:
                    trade["hit"].append(name)
                    events.append(label)

                    if name == "tp3":
                        done = True

        with LOCK:
            if OPEN and OPEN.get("since") == trade.get("since"):
                OPEN.update(trade)

        for event in events:
            text = (
                f"📊 СДЕЛКА {event}\n\n"
                f"{side}\n"
                f"Вход: {trade['entry']-trade.get('off',0):.2f}\n"
                f"SL: {trade['sl']-trade.get('off',0):.2f}\n"
                f"TP1: {trade['tp1']-trade.get('off',0):.2f}\n"
                f"TP2: {trade['tp2']-trade.get('off',0):.2f}\n"
                f"TP3: {trade['tp3']-trade.get('off',0):.2f}\n\n"
                "⚠️ Мониторинг свечей, не реальное исполнение."
            )

            off = trade.get("off", 0)
            level = trade["sl"] if event == "SL" else trade[event.lower()]
            try:
                pic = event_card(event, side, level - off, trade["entry"] - off)
            except Exception as e:
                log.error("Event card: %s", e)
                pic = None
            for chat in chats:
                if pic:
                    photo(chat, pic, text)
                else:
                    send(chat, text)

            channel_send(text, pic)

        if done:
            result = events[-1] if events else "UNKNOWN"

            with LOCK:
                JOURNAL.append(result)

                if result == "SL":
                    LOSS["streak"] += 1
                    LOSS["losses"] += 1
                else:
                    LOSS["streak"] = 0
                    LOSS["wins"] += 1

                OPEN.clear()

        save_state()

    except Exception as e:
        log.error("TP monitor: %s", e)


# ============================================================
# AUTO SCANNER
# ============================================================

def auto():
    global LAST_SIGNAL
    global SIGNALS_TODAY

    load_state()

    last_scan = 0

    while True:
        try:
            now = datetime.now().astimezone()

            if time.time() - last_scan >= SCAN_SECONDS:
                last_scan = time.time()

                df = fetch()
                i = check_data(df)

                chats = subs()

                env_chat = (
                    os.environ.get("TELEGRAM_CHAT_ID")
                    or os.environ.get("CHAT_ID")
                )

                if env_chat:
                    try:
                        chats.add(int(env_chat))
                    except Exception:
                        chats.add(env_chat)

                if OPEN:
                    check_tp(chats)
                    time.sleep(1)
                    continue

                day = str(now.date())

                if LOSS["day"] != day:
                    LOSS["day"] = day
                    LOSS["streak"] = 0
                    SIGNALS_TODAY = 0

                if SIGNALS_TODAY >= MAX_SIGNALS_DAY:
                    log.warning("Daily signal limit reached")
                    continue

                if LOSS["streak"] >= MAX_LOSSES_DAY:
                    log.warning("Daily loss stop reached")
                    continue

                side = pick(df, i)

                if not side:
                    r = df.iloc[i]
                    buy, sell = scores(df, i)
                    reasons = []
                    if float(r.adx) < MIN_ADX:
                        reasons.append(f"ADX {float(r.adx):.1f}<{MIN_ADX}")
                    if max(buy, sell) < MIN_SCORE:
                        reasons.append(f"score BUY={buy}/7 SELL={sell}/7; need {MIN_SCORE}")
                    if buy > sell and not (50 <= float(r.rsi) <= 75):
                        reasons.append(f"BUY RSI filter {float(r.rsi):.1f} not in 50-75")
                    if sell > buy and not (25 <= float(r.rsi) <= 50):
                        reasons.append(f"SELL RSI filter {float(r.rsi):.1f} not in 25-50")
                    if buy == sell:
                        reasons.append("scores tied / no direction")
                    log.info(
                        "NO SIGNAL | close=%.2f ADX=%.1f RSI=%.1f BUY=%s SELL=%s | %s",
                        float(r.close), float(r.adx), float(r.rsi), buy, sell,
                        "; ".join(reasons) or "no valid setup"
                    )
                    continue

                key = str(df.ts.iloc[i]) + "_" + side

                if key in SEEN:
                    continue

                if time.time() - LAST_SIGNAL < MIN_SIGNAL_GAP:
                    continue

                entry = float(df.close.iloc[i])

                sl, tp1, tp2, tp3, risk = levels(
                    df, i, side, entry
                )

                with LOCK:
                    OPEN.update({
                        "side": side,
                        "entry": entry,
                        "sl": sl,
                        "tp1": tp1,
                        "tp2": tp2,
                        "tp3": tp3,
                        "hit": [],
                        "since": str(df.ts.iloc[i]),
                        "off": price_offset(df)
                    })

                SEEN.add(key)
                LAST_SIGNAL = time.time()
                SIGNALS_TODAY += 1
                LOSS["signals"] += 1

                save_state()

                text = caption(df, i, side, entry)

                try:
                    pic = card(df, i, side, entry)
                except Exception as e:
                    log.error("Card generation: %s", e)
                    pic = None

                send_signal_to_chat_and_channel(chats, text, pic)

                log.info("AUTO SIGNAL %s", side)

        except Exception as e:
            log.error("AUTO ERROR: %s", e)

        time.sleep(10)


# ============================================================
# HANDLER
# ============================================================

def handle(chat, text):
    s = subs()

    if text == "/start":
        s.add(chat)
        save_subs(s)

        send(
            chat,
            f"🏆 {VERSION}\n\n"
            "Бот включён.\n\n"
            "M5 / M15 / H1\n"
            "BUY / SELL / WAIT\n"
            "Entry / SL / TP1 / TP2 / TP3\n\n"
            "Автоматическое сканирование каждые 60 секунд.\n"
            "Фильтры сигналов 28.3 смягчены; причины WAIT пишутся в Render Logs.\n\n"
            f"Источник: {SOURCE}\n\n"
            "⚠️ Не является гарантией прибыли."
        )

    elif text == "/stop":
        s.discard(chat)
        save_subs(s)
        send(chat, "Уведомления выключены.")

    elif text in ("/signal", "📊 СИГНАЛ"):
        check(chat)

    elif text in ("/impulse", "🚀 ИМПУЛЬС"):
        try:
            df = fetch()
            check_data(df)
            send(chat, impulse_text(df))
        except Exception as e:
            send(chat, f"Ошибка импульса:\n{str(e)[:400]}")

    elif text in ("/price", "💰 ЦЕНА"):
        try:
            df = fetch()
            i = check_data(df)
            r = df.iloc[i]

            send(
                chat,
                f"💰 Bybit XAUUSD.s: {bybit(df, r.close):.2f}\n\n"
                f"Источник: {SOURCE}\n"
                "Цены под Bybit XAUUSD.s."
            )
        except Exception as e:
            send(chat, f"Ошибка цены:\n{str(e)[:400]}")

    elif text in ("/status", "📡 СТАТУС"):
        try:
            df = fetch()
            i = check_data(df)
            r = df.iloc[i]

            buy, sell = scores(df, i)

            send(
                chat,
                f"📡 {VERSION}\n\n"
                f"Цена Bybit: {bybit(df, r.close):.2f}\n"
                f"ADX: {r.adx:.1f}\n"
                f"RSI: {r.rsi:.1f}\n\n"
                f"BUY: {buy}/7\n"
                f"SELL: {sell}/7\n\n"
                f"Открытая сделка: {OPEN.get('side', 'НЕТ')}\n"
                f"Источник: {SOURCE}\n\n"
                f"Канал: {CHANNEL_ID}"
            )
        except Exception as e:
            send(chat, f"Ошибка статуса:\n{str(e)[:400]}")

    elif text in ("/news", "📰 НОВОСТИ"):
        send(chat, news_text())

    elif text in ("/trend", "🔄 ТРЕНД"):
        try:
            df = fetch()
            check_data(df)
            send(chat, trend_text(df))
        except Exception as e:
            send(chat, f"Ошибка тренда:\n{str(e)[:400]}")

    elif text in ("/why", "❓ ПОЧЕМУ НЕТ СИГНАЛА"):
        try:
            df = fetch()
            check_data(df)
            send(chat, why_text(df))
        except Exception as e:
            send(chat, f"Ошибка анализа:\n{str(e)[:400]}")

    elif text in ("/stats", "📈 СТАТИСТИКА"):
        c = Counter(JOURNAL)

        send(
            chat,
            "📈 СТАТИСТИКА\n\n"
            f"Сигналов: {LOSS['signals']}\n"
            f"TP1: {c['TP1']}\n"
            f"TP2: {c['TP2']}\n"
            f"TP3: {c['TP3']}\n"
            f"SL: {c['SL']}\n"
            f"Побед: {LOSS['wins']}\n"
            f"Убытков: {LOSS['losses']}\n"
            f"Серия убытков: {LOSS['streak']}"
        )

    elif text in ("/channel_test", "📢 ТЕСТ КАНАЛА"):
        ok = channel_test()
        send(
            chat,
            "✅ Тест публикации выполнен."
            if ok else
            "❌ Тест не прошёл. Открой Render Logs и найди CHANNEL SEND ERROR."
        )

    else:
        send(
            chat,
            "Команды:\n\n"
            "/start\n/signal\n/impulse\n/price\n"
            "/status\n/news\n/trend\n/why\n/stats\n/stop\n/channel_test"
        )


# ============================================================
# HEALTH SERVER
# ============================================================

def health():
    from http.server import BaseHTTPRequestHandler, HTTPServer

    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"GOLD AI PRO OK")

        def log_message(self, *a):
            pass

    port = int(os.environ.get("PORT", "10000"))

    HTTPServer(
        ("0.0.0.0", port),
        H
    ).serve_forever()



# --- KEEP ALIVE ONLY: ping own Render URL so the free service does not sleep ---
def keep_alive():
    url = (os.environ.get("RENDER_EXTERNAL_URL") or "").strip()
    if not url:
        log.warning("KEEP ALIVE off: RENDER_EXTERNAL_URL is empty")
        return
    while True:
        time.sleep(600)
        try:
            requests.get(url, timeout=30)
            log.info("KEEP ALIVE ping ok")
        except Exception as e:
            log.warning("KEEP ALIVE ping failed: %s", e)

# ============================================================
# MAIN
# ============================================================

if __name__ == "__main__":
    if not TOKEN:
        raise SystemExit("Set BOT_TOKEN in Render Environment")

    load_state()

    threading.Thread(
        target=health,
        daemon=True
    ).start()

    # Single auto-scanner thread in this process.
    threading.Thread(
        target=auto,
        daemon=True
    ).start()

    threading.Thread(
        target=keep_alive,
        daemon=True
    ).start()

    print(VERSION + " STARTED")
    print("CHANNEL_ID =", CHANNEL_ID)

    if CHANNEL_TEST_ON_START:
        threading.Thread(
            target=channel_test,
            daemon=True
        ).start()

    offset = None

    while True:
        try:
            r = requests.get(
                API + "/getUpdates",
                params={
                    "timeout": 30,
                    "offset": offset
                },
                timeout=40
            )

            r.raise_for_status()
            data = r.json()

            for update in data.get("result", []):
                offset = update["update_id"] + 1

                message = update.get("message") or {}

                if message.get("chat") and message.get("text"):
                    try:
                        handle(
                            message["chat"]["id"],
                            message["text"].strip()
                        )
                    except Exception as e:
                        log.error("HANDLE ERROR: %s", e)

        except Exception as e:
            log.error("POLLING ERROR: %s", e)
            time.sleep(5)
