#!/usr/bin/env python3
# ============================================================
# GOLD AI PRO SUPER 27.0
# FREE TELEGRAM GOLD ANALYZER
# BUY / SELL / WAIT
# M5 + M15 + H1
# Entry / SL / TP1 / TP2 / TP3
# Auto scan / News / Trend / Impulse / Statistics
# ============================================================

import os
import json
import time
import threading
import logging
import xml.etree.ElementTree as ET

from pathlib import Path
from datetime import datetime, timezone
from collections import Counter

import requests
import numpy as np
import pandas as pd

# ============================================================
# CONFIG
# ============================================================

VERSION = "GOLD AI PRO SUPER 27.0"

TOKEN = (
    os.environ.get("BOT_TOKEN")
    or os.environ.get("TELEGRAM_BOT_TOKEN")
    or os.environ.get("TELEGRAM_TOKEN")
    or ""
)

API = f"https://api.telegram.org/bot{TOKEN}"

LOT = float(os.environ.get("LOT", "0.01"))

SCAN_SECONDS = 60
SIGNAL_INTERVAL = 300
MIN_SIGNAL_GAP = 1800

MAX_SIGNALS_DAY = 5
MAX_LOSSES_DAY = 3

MIN_ADX = 22
MIN_SCORE = 5

ATR_SL = 1.5
ATR_TP1 = 1.0
ATR_TP2 = 2.0
ATR_TP3 = 3.0

MAX_DATA_AGE = 15
MAX_TRADE_HOURS = 6

BASE = Path(__file__).resolve().parent

SUBS = BASE / "subs.json"
STATE = BASE / "open_state.json"
OFFSET_FILE = BASE / "offset.json"

ASSETS = BASE / "assets"

# ============================================================
# TELEGRAM KEYBOARD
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

LOCK = threading.Lock()

SENT = set()

LAST_SIGNAL = None

SIGNALS_TODAY = 0

# ============================================================
# LOGGING
# ============================================================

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

        log.error("Telegram send: %s", e)


def photo(chat, path, caption):

    try:

        with open(path, "rb") as f:

            requests.post(
                API + "/sendPhoto",
                data={
                    "chat_id": chat,
                    "caption": caption
                },
                files={
                    "photo": f
                },
                timeout=60
            )

    except Exception as e:

        log.error("Photo send: %s", e)

        send(chat, caption)


def subs():

    try:

        return set(
            json.loads(SUBS.read_text())
        )

    except Exception:

        return set()


def save_subs(s):

    SUBS.write_text(
        json.dumps(
            sorted(s),
            ensure_ascii=False
        )
    )


# ============================================================
# SAVE / RESTORE STATE
# ============================================================

def save_state():

    try:

        data = {
            "open": OPEN,
            "journal": JOURNAL[-1000:],
            "loss": LOSS
        }

        STATE.write_text(
            json.dumps(
                data,
                ensure_ascii=False
            )
        )

    except Exception as e:

        log.error("State save: %s", e)


def load_state():

    global OPEN

    try:

        data = json.loads(
            STATE.read_text()
        )

        OPEN.update(
            data.get("open") or {}
        )

        JOURNAL.extend(
            data.get("journal") or []
        )

        LOSS.update(
            data.get("loss") or {}
        )

    except Exception:

        pass


# ============================================================
# MARKET DATA
# Yahoo GC=F candles + Gold API spot price
# Not guaranteed identical to broker XAUUSD.s
# ============================================================

def fetch():

    url = (
        "https://query1.finance.yahoo.com/"
        "v8/finance/chart/GC%3DF"
    )

    params = {
        "interval": "5m",
        "range": "5d"
    }

    r = requests.get(
        url,
        params=params,
        headers={
            "User-Agent": "Mozilla/5.0"
        },
        timeout=30
    )

    r.raise_for_status()

    data = r.json()

    result = data["chart"]["result"][0]

    q = result["indicators"]["quote"][0]

    df = pd.DataFrame({

        "ts": pd.to_datetime(
            result["timestamp"],
            unit="s",
            utc=True
        ),

        "open": q["open"],
        "high": q["high"],
        "low": q["low"],
        "close": q["close"],
        "volume": q["volume"]

    })

    df = df.dropna().reset_index(drop=True)

    if len(df) < 200:

        raise RuntimeError(
            "Недостаточно свечей"
        )

    # ---------------- EMA ----------------

    df["ema20"] = df.close.ewm(
        span=20,
        adjust=False
    ).mean()

    df["ema50"] = df.close.ewm(
        span=50,
        adjust=False
    ).mean()

    df["ema200"] = df.close.ewm(
        span=200,
        adjust=False
    ).mean()

    # ---------------- RSI ----------------

    delta = df.close.diff()

    up = delta.clip(
        lower=0
    ).ewm(
        alpha=1/14,
        adjust=False
    ).mean()

    down = (-delta.clip(
        upper=0
    )).ewm(
        alpha=1/14,
        adjust=False
    ).mean()

    rs = up / down.replace(
        0,
        np.nan
    )

    df["rsi"] = 100 - 100 / (1 + rs)

    # ---------------- ATR ----------------

    tr = pd.concat(

        [
            df.high - df.low,

            (df.high - df.close.shift()).abs(),

            (df.low - df.close.shift()).abs()

        ],

        axis=1

    ).max(axis=1)

    df["atr"] = tr.ewm(
        alpha=1/14,
        adjust=False
    ).mean()

    # ---------------- MACD ----------------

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

    # ---------------- M15 ----------------

    m15 = df.set_index(
        "ts"
    ).resample(
        "15min"
    ).agg({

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

    m15["slope"] = (
        m15.ema50 -
        m15.ema50.shift(3)
    )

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

    trm = pd.concat(

        [
            m15.high - m15.low,

            (m15.high - m15.close.shift()).abs(),

            (m15.low - m15.close.shift()).abs()

        ],

        axis=1

    ).max(axis=1)

    atrm = trm.ewm(
        alpha=1/14,
        adjust=False
    ).mean()

    pdi = (
        100 *
        pd.Series(plus_dm).ewm(
            alpha=1/14,
            adjust=False
        ).mean() /
        atrm
    )

    mdi = (
        100 *
        pd.Series(minus_dm).ewm(
            alpha=1/14,
            adjust=False
        ).mean() /
        atrm
    )

    dx = (
        100 *
        abs(pdi - mdi) /
        (pdi + mdi).replace(0, np.nan)
    )

    m15["adx"] = dx.ewm(
        alpha=1/14,
        adjust=False
    ).mean()

    # ---------------- H1 ----------------

    h1 = df.set_index(
        "ts"
    ).resample(
        "60min"
    ).agg({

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

    # Avoid using future or incomplete candles

    m15["valid"] = (
        m15.ts +
        pd.Timedelta(minutes=15)
    )

    h1["valid"] = (
        h1.ts +
        pd.Timedelta(hours=1)
    )

    df = pd.merge_asof(

        df,

        m15[
            [
                "valid",
                "close",
                "ema50",
                "ema200",
                "slope",
                "adx"
            ]
        ].rename(

            columns={
                "close": "m15",
                "ema50": "m15_ema50",
                "ema200": "m15_ema200"
            }

        ),

        left_on="ts",
        right_on="valid",
        direction="backward"

    )

    df = pd.merge_asof(

        df,

        h1[
            [
                "valid",
                "close",
                "ema50",
                "ema200"
            ]
        ].rename(

            columns={
                "close": "h1",
                "ema50": "h1_ema50",
                "ema200": "h1_ema200"
            }

        ),

        left_on="ts",
        right_on="valid",
        direction="backward"

    )

    df["local"] = df.ts.dt.tz_convert(
        "Asia/Jerusalem"
    )

    return df


# ============================================================
# SPOT PRICE
# ============================================================

def spot_price():

    url = "https://api.gold-api.com/price/XAU"

    r = requests.get(
        url,
        timeout=15
    )

    r.raise_for_status()

    price = float(
        r.json()["price"]
    )

    if not np.isfinite(price):

        raise RuntimeError(
            "Invalid spot price"
        )

    return price


def offset(df):

    spot = spot_price()

    futures = float(
        df.close.iloc[-1]
    )

    off = futures - spot

    if not -100 <= off <= 100:

        raise RuntimeError(
            "Price mismatch too large"
        )

    return off


def price_now(df):

    return float(
        df.close.iloc[-1]
    ) - offset(df)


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


# ============================================================
# SIGNAL
# ============================================================

def pick(df, i):

    r = df.iloc[i]

    if pd.isna(r.adx):

        return None

    if pd.isna(r.atr):

        return None

    if r.adx < MIN_ADX:

        return None

    buy, sell = scores(df, i)

    # Avoid overbought / oversold chasing

    if buy >= MIN_SCORE and buy > sell:

        if 52 <= r.rsi <= 72:

            return "BUY"

    if sell >= MIN_SCORE and sell > buy:

        if 28 <= r.rsi <= 48:

            return "SELL"

    return None


# ============================================================
# LEVELS
# ============================================================

def levels(df, i, side, entry):

    r = df.iloc[i]

    s = 1 if side == "BUY" else -1

    risk = max(
        ATR_SL * r.atr,
        0.5
    )

    sl = entry - s * risk

    tp1 = entry + s * risk * ATR_TP1

    tp2 = entry + s * risk * ATR_TP2

    tp3 = entry + s * risk * ATR_TP3

    return sl, tp1, tp2, tp3, risk


# ============================================================
# SIGNAL CARD
# PRESERVE YOUR IMAGES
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
        df,
        i,
        side,
        entry
    )

    off = offset(df)

    s = 1 if side == "BUY" else -1

    def font(size):

        try:

            return ImageFont.truetype(

                "/usr/share/fonts/truetype/dejavu/DejaVuSerif-Bold.ttf",

                size

            )

        except Exception:

            return ImageFont.load_default()

    if art_path.exists():

        a = Image.open(
            art_path
        ).convert("RGB")

        a.thumbnail(
            (1080, 1080)
        )

        img = Image.new(
            "RGB",
            (1080, 1750),
            (0, 0, 0)
        )

        img.paste(

            a,

            (
                (1080 - a.width) // 2,
                0
            )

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

        c(
            1160,
            f"{side} · ВХОД {entry-off:.2f}",
            78,
            (212, 175, 55)
        )

        c(
            1270,
            f"SL {sl-off:.2f}",
            72,
            (255, 90, 90)
        )

        c(
            1380,
            f"TP1 {tp1-off:.2f}",
            72,
            (120, 255, 170)
        )

        c(
            1490,
            f"TP2 {tp2-off:.2f}",
            72,
            (120, 255, 170)
        )

        c(
            1600,
            f"TP3 {tp3-off:.2f}",
            72,
            (120, 255, 170)
        )

        path = BASE / "signal_card.png"

        img.save(path)

        return path

    # fallback card

    W, H = 1000, 1400

    img = Image.new(
        "RGB",
        (W, H),
        (5, 5, 8)
    )

    d = ImageDraw.Draw(img)

    gold = (212, 175, 55)

    accent = (

        (46, 204, 113)

        if side == "BUY"

        else (255, 64, 64)

    )

    def center(y, text, size, fill):

        d.text(

            (W / 2, y),

            text,

            font=font(size),

            fill=fill,

            anchor="mm"

        )

    for inset, wdt in [

        (24, 6),

        (48, 2),

        (70, 1)

    ]:

        d.rectangle(

            [
                inset,
                inset,
                W - inset,
                H - inset
            ],

            outline=gold,

            width=wdt

        )

    center(
        270,
        VERSION,
        58,
        gold
    )

    center(
        370,
        side,
        84,
        accent
    )

    center(
        540,
        f"ВХОД {entry-off:.2f}",
        62,
        gold
    )

    center(
        650,
        f"SL {sl-off:.2f}",
        62,
        (255, 100, 100)
    )

    center(
        760,
        f"TP1 {tp1-off:.2f}",
        62,
        (120, 255, 170)
    )

    center(
        870,
        f"TP2 {tp2-off:.2f}",
        62,
        (120, 255, 170)
    )

    center(
        980,
        f"TP3 {tp3-off:.2f}",
        62,
        (120, 255, 170)
    )

    path = BASE / "signal_card.png"

    img.save(path)

    return path


def caption(df, i, side, entry):

    sl, tp1, tp2, tp3, risk = levels(
        df,
        i,
        side,
        entry
    )

    off = offset(df)

    return (

        f"{'🟢' if side == 'BUY' else '🔴'} "

        f"{side} XAUUSD.s\n\n"

        f"Вход: {entry-off:.2f}\n"

        f"SL: {sl-off:.2f}\n"

        f"TP1: {tp1-off:.2f}\n"

        f"TP2: {tp2-off:.2f}\n"

        f"TP3: {tp3-off:.2f}\n\n"

        f"ADX: {df.iloc[i].adx:.1f}\n"

        f"RSI: {df.iloc[i].rsi:.1f}\n\n"

        f"Лот: {LOT:.2f}\n"

        f"⚠️ Цена источника может отличаться от брокера."

    )


# ============================================================
# NEWS
# ============================================================

NEWS_FEEDS = [

    "https://www.forexlive.com/feed/news",

    "https://feeds.marketwatch.com/marketwatch/topstories/",

    "https://www.federalreserve.gov/feeds/press_all.xml"

]

NEWS_WORDS = (

    "gold",
    "fed",
    "federal reserve",
    "cpi",
    "inflation",
    "jobs report",
    "nonfarm",
    "payroll",
    "interest rate",
    "powell",
    "dollar",
    "treasury",
    "fomc",
    "gdp",
    "pce",
    "unemployment"

)


def fetch_news(limit=10):

    items = []

    for url in NEWS_FEEDS:

        try:

            r = requests.get(

                url,

                headers={
                    "User-Agent": "Mozilla/5.0"
                },

                timeout=15

            )

            root = ET.fromstring(
                r.content
            )

            for item in root.iter():

                title = (

                    item.findtext("title")

                    or ""

                ).strip()

                low = title.lower()

                if (

                    title

                    and any(
                        w in low
                        for w in NEWS_WORDS
                    )

                ):

                    items.append(title)

        except Exception:

            continue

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

        return (
            "📰 Важных новостей "
            "не найдено."
        )

    return (

        "📰 НОВОСТИ ЗОЛОТА\n\n"

        + "\n".join(
            "• " + x
            for x in items
        )

    )


# ============================================================
# TREND
# ============================================================

def trend_text(df):

    r = df.iloc[-2]

    side = (

        "ВВЕРХ 🟢"

        if r.m15 > r.m15_ema50

        else "ВНИЗ 🔴"

    )

    buy, sell = scores(
        df,
        len(df) - 2
    )

    price = price_now(df)

    return (

        f"🔄 ТРЕНД M15: {side}\n\n"

        f"Цена: {price:.2f}\n"

        f"ADX: {r.adx:.1f}\n"

        f"RSI: {r.rsi:.1f}\n\n"

        f"BUY: {buy}/7\n"

        f"SELL: {sell}/7"

    )


# ============================================================
# WHY NO SIGNAL
# ============================================================

def why_text(df):

    i = len(df) - 2

    r = df.iloc[i]

    buy, sell = scores(
        df,
        i
    )

    reasons = []

    if r.adx < MIN_ADX:

        reasons.append(
            "ADX ниже минимума"
        )

    if buy < MIN_SCORE and sell < MIN_SCORE:

        reasons.append(
            "Недостаточно подтверждений"
        )

    if buy == sell:

        reasons.append(
            "Нет преимущества направления"
        )

    if not reasons:

        reasons.append(
            "Нет чистого входа"
        )

    return (

        "❓ ПОЧЕМУ НЕТ СИГНАЛА\n\n"

        f"Цена: {price_now(df):.2f}\n"

        f"ADX: {r.adx:.1f}\n"

        f"RSI: {r.rsi:.1f}\n"

        f"BUY: {buy}/7\n"

        f"SELL: {sell}/7\n\n"

        + "\n".join(
            "• " + x
            for x in reasons
        )

    )


# ============================================================
# CHECK SIGNAL
# ============================================================

def check(chat):

    try:

        df = fetch()

        i = len(df) - 2

        age = (

            pd.Timestamp.now(
                tz="UTC"
            ) - df.ts.iloc[i]

        ).total_seconds() / 60

        if age > MAX_DATA_AGE:

            send(

                chat,

                "⚠️ Данные устарели.\n"
                "Сигнал запрещён."

            )

            return

        side = pick(
            df,
            i
        )

        if not side:

            send(
                chat,
                why_text(df)
            )

            return

        entry = float(
            df.close.iloc[i]
        )

        text = caption(
            df,
            i,
            side,
            entry
        )

        pic = card(
            df,
            i,
            side,
            entry
        )

        photo(
            chat,
            pic,
            text
        )

    except Exception as e:

        log.error(
            "Signal error: %s",
            e
        )

        send(

            chat,

            "⚠️ Ошибка данных.\n"
            "Сигнала нет."

        )


# ============================================================
# IMPULSE
# ============================================================

def impulse_text(df):

    r = df.iloc[-2]

    body = abs(
        r.close - r.open
    )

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

            f"Цена: {price_now(df):.2f}\n\n"

            "⚠️ Не входить вслепую "
            "после длинной свечи."

        )

    return (

        "🚀 СИЛЬНОГО ИМПУЛЬСА НЕТ\n\n"

        f"Сила: {strength:.2f} ATR"

    )


# ============================================================
# TP MONITOR
# ============================================================

def check_tp(chats):

    if not OPEN:

        return

    try:

        df = fetch()

        r = df.iloc[-2]

        side = OPEN["side"]

        s = 1 if side == "BUY" else -1

        events = []

        done = False

        for name in (

            "tp1",
            "tp2",
            "tp3"

        ):

            if name in OPEN["hit"]:

                continue

            target = OPEN[name]

            hit = (

                r.high >= target

                if s == 1

                else r.low <= target

            )

            if hit:

                OPEN["hit"].append(
                    name
                )

                events.append(
                    name.upper()
                )

                if name == "tp3":

                    done = True

        stop = (

            r.low <= OPEN["sl"]

            if s == 1

            else r.high >= OPEN["sl"]

        )

        if stop:

            events.append(
                "SL"
            )

            done = True

        for event in events:

            text = (

                f"📊 СДЕЛКА {event}\n\n"

                f"{side}\n"

                f"Вход: {OPEN['entry']:.2f}\n"

                f"SL: {OPEN['sl']:.2f}\n"

                f"TP1: {OPEN['tp1']:.2f}\n"

                f"TP2: {OPEN['tp2']:.2f}\n"

                f"TP3: {OPEN['tp3']:.2f}"

            )

            for chat in chats:

                send(
                    chat,
                    text
                )

        if done:

            JOURNAL.append(
                events[-1]
            )

            if events[-1] == "SL":

                LOSS["streak"] += 1

                LOSS["losses"] += 1

            else:

                LOSS["streak"] = 0

                LOSS["wins"] += 1

            OPEN.clear()

        save_state()

    except Exception as e:

        log.error(
            "TP monitor: %s",
            e
        )


# ============================================================
# AUTO SCANNER
# ============================================================

def auto():

    global LAST_SIGNAL
    global SIGNALS_TODAY

    load_state()

    seen = set()

    last_scan = 0

    while True:

        try:

            now = pd.Timestamp.now(
                tz="Asia/Jerusalem"
            )

            if time.time() - last_scan >= SCAN_SECONDS:

                last_scan = time.time()

                df = fetch()

                i = len(df) - 2

                age = (

                    pd.Timestamp.now(
                        tz="UTC"
                    ) - df.ts.iloc[i]

                ).total_seconds() / 60

                chats = subs()

                env_chat = (

                    os.environ.get(
                        "TELEGRAM_CHAT_ID"
                    )

                    or os.environ.get(
                        "CHAT_ID"
                    )

                )

                if env_chat:

                    chats.add(
                        int(env_chat)
                    )

                # TP monitor

                if OPEN:

                    check_tp(
                        chats
                    )

                    time.sleep(1)

                    continue

                # Data freshness

                if age > MAX_DATA_AGE:

                    log.warning(
                        "Old market data"
                    )

                    continue

                # Daily reset

                day = str(
                    now.date()
                )

                if LOSS["day"] != day:

                    LOSS["day"] = day

                    LOSS["streak"] = 0

                    SIGNALS_TODAY = 0

                # Daily safety limits

                if SIGNALS_TODAY >= MAX_SIGNALS_DAY:

                    continue

                if LOSS["streak"] >= MAX_LOSSES_DAY:

                    log.warning(
                        "Daily loss stop"
                    )

                    continue

                # Signal

                side = pick(
                    df,
                    i
                )

                if not side:

                    continue

                key = (

                    str(df.ts.iloc[i])

                    + "_"

                    + side

                )

                if key in seen:

                    continue

                if LAST_SIGNAL is not None:

                    if (

                        now - LAST_SIGNAL

                    ).total_seconds() < MIN_SIGNAL_GAP:

                        continue

                entry = float(
                    df.close.iloc[i]
                )

                sl, tp1, tp2, tp3, risk = levels(

                    df,

                    i,

                    side,

                    entry

                )

                OPEN.update({

                    "side": side,

                    "entry": entry,

                    "sl": sl,

                    "tp1": tp1,

                    "tp2": tp2,

                    "tp3": tp3,

                    "hit": [],

                    "since": str(
                        df.ts.iloc[i]
                    )

                })

                save_state()

                seen.add(
                    key
                )

                LAST_SIGNAL = now

                SIGNALS_TODAY += 1

                LOSS["signals"] += 1

                text = caption(

                    df,

                    i,

                    side,

                    entry

                )

                try:

                    pic = card(

                        df,

                        i,

                        side,

                        entry

                    )

                except Exception:

                    pic = None

                for chat in chats:

                    if pic:

                        photo(
                            chat,
                            pic,
                            text
                        )

                    else:

                        send(
                            chat,
                            text
                        )

                log.info(
                    "Signal %s",
                    side
                )

        except Exception as e:

            log.error(
                "AUTO ERROR: %s",
                e
            )

        time.sleep(10)


# ============================================================
# COMMAND HANDLER
# ============================================================

def handle(chat, text):

    s = subs()

    if text == "/start":

        s.add(
            chat
        )

        save_subs(
            s
        )

        send(

            chat,

            f"🏆 {VERSION}\n\n"

            "Бот включён.\n\n"

            "M5 / M15 / H1\n"

            "BUY / SELL / WAIT\n"

            "Entry / SL / TP1 / TP2 / TP3\n\n"

            "Автоматическое сканирование.\n\n"

            "⚠️ Не является гарантией прибыли."

        )

    elif text == "/stop":

        s.discard(
            chat
        )

        save_subs(
            s
        )

        send(
            chat,
            "Уведомления выключены."
        )

    elif text in (

        "/signal",

        "📊 СИГНАЛ"

    ):

        check(
            chat
        )

    elif text in (

        "/impulse",

        "🚀 ИМПУЛЬС"

    ):

        try:

            df = fetch()

            send(

                chat,

                impulse_text(
                    df
                )

            )

        except Exception:

            send(
                chat,
                "Ошибка данных."
            )

    elif text in (

        "/price",

        "💰 ЦЕНА"

    ):

        try:

            df = fetch()

            send(

                chat,

                f"💰 XAU/USD ≈ {price_now(df):.2f}\n\n"

                "⚠️ Цена может отличаться "
                "от брокера."

            )

        except Exception:

            send(
                chat,
                "Ошибка цены."
            )

    elif text in (

        "/status",

        "📡 СТАТУС"

    ):

        try:

            df = fetch()

            r = df.iloc[-2]

            buy, sell = scores(
                df,
                len(df) - 2
            )

            send(

                chat,

                f"📡 {VERSION}\n\n"

                f"Цена: {price_now(df):.2f}\n"

                f"ADX: {r.adx:.1f}\n"

                f"RSI: {r.rsi:.1f}\n\n"

                f"BUY: {buy}/7\n"

                f"SELL: {sell}/7\n\n"

                f"Открытая сделка: "
                f"{OPEN.get('side', 'НЕТ')}"

            )

        except Exception:

            send(
                chat,
                "Ошибка статуса."
            )

    elif text in (

        "/news",

        "📰 НОВОСТИ"

    ):

        send(
            chat,
            news_text()
        )

    elif text in (

        "/trend",

        "🔄 ТРЕНД"

    ):

        try:

            send(

                chat,

                trend_text(
                    fetch()
                )

            )

        except Exception:

            send(
                chat,
                "Ошибка тренда."
            )

    elif text in (

        "/why",

        "❓ ПОЧЕМУ НЕТ СИГНАЛА"

    ):

        try:

            send(

                chat,

                why_text(
                    fetch()
                )

            )

        except Exception:

            send(
                chat,
                "Ошибка анализа."
            )

    elif text in (

        "/stats",

        "📈 СТАТИСТИКА"

    ):

        c = Counter(
            JOURNAL
        )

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

    else:

        send(

            chat,

            "Команды:\n\n"

            "/start\n"

            "/signal\n"

            "/impulse\n"

            "/price\n"

            "/status\n"

            "/news\n"

            "/trend\n"

            "/why\n"

            "/stats\n"

            "/stop"

        )


# ============================================================
# HEALTH SERVER
# ============================================================

def health():

    from http.server import (

        BaseHTTPRequestHandler,

        HTTPServer

    )

    class H(
        BaseHTTPRequestHandler
    ):

        def do_GET(self):

            self.send_response(
                200
            )

            self.end_headers()

            self.wfile.write(
                b"OK"
            )

        def log_message(
            self,
            *a
        ):

            pass

    HTTPServer(

        (

            "0.0.0.0",

            int(
                os.environ.get(
                    "PORT",
                    "10000"
                )
            )

        ),

        H

    ).serve_forever()


# ============================================================
# MAIN
# ============================================================

if __name__ == "__main__":

    if not TOKEN:

        raise SystemExit(
            "Set BOT_TOKEN in Render Environment"
        )

    load_state()

    threading.Thread(

        target=health,

        daemon=True

    ).start()

    threading.Thread(

        target=auto,

        daemon=True

    ).start()

    print(
        VERSION + " STARTED"
    )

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

            for update in data.get(
                "result",
                []
            ):

                offset = (
                    update["update_id"] + 1
                )

                message = (

                    update.get(
                        "message"
                    )

                    or {}

                )

                if (

                    message.get(
                        "chat"
                    )

                    and message.get(
                        "text"
                    )

                ):

                    try:

                        handle(

                            message["chat"]["id"],

                            message["text"].strip()

                        )

                    except Exception as e:

                        log.error(
                            "HANDLE ERROR: %s",
                            e
                        )

        except Exception as e:

            log.error(
                "POLLING ERROR: %s",
                e
            )

            time.sleep(
                5
            )
