#!/usr/bin/env python3
import json, os, threading, time
from pathlib import Path
import numpy as np, pandas as pd, requests

TOKEN = (os.environ.get("BOT_TOKEN") or os.environ.get("TELEGRAM_BOT_TOKEN")
         or os.environ.get("TELEGRAM_TOKEN") or "")
API = f"https://api.telegram.org/bot{TOKEN}"
LOT = 0.10
SUBS = Path(__file__).with_name("subs.json")
KEYS = {"keyboard": [[{"text": "📊 СИГНАЛ"}, {"text": "🚀 ИМПУЛЬС"}],
                     [{"text": "💰 ЦЕНА"}, {"text": "📡 СТАТУС"}],
                     [{"text": "📰 НОВОСТИ"}, {"text": "🔄 ТРЕНД"}],
                     [{"text": "❓ ПОЧЕМУ НЕТ СИГНАЛА"}, {"text": "📈 СТАТИСТИКА"}]],
        "resize_keyboard": True}
BLACKOUT = [("2026-12-23 15:00", "2026-12-23 16:30"),
            ("2026-12-24 15:00", "2026-12-24 16:15"),
            ("2026-12-25 00:00", "2026-12-26 00:00"),
            ("2027-01-08 15:00", "2027-01-08 16:30"),
            ("2027-01-13 15:00", "2027-01-13 16:30"),
            ("2027-01-14 15:00", "2027-01-14 16:15"),
            ("2027-01-27 20:30", "2027-01-27 22:00"),
            ("2027-01-28 15:00", "2027-01-28 16:30")]

def fetch():
    url = "https://query1.finance.yahoo.com/v8/finance/chart/GC%3DF?interval=5m&range=10d"
    r = requests.get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=30).json()
    res = r["chart"]["result"][0]; q = res["indicators"]["quote"][0]
    df = pd.DataFrame({"ts": pd.to_datetime(res["timestamp"], unit="s", utc=True),
                       "open": q["open"], "high": q["high"], "low": q["low"],
                       "close": q["close"], "volume": q["volume"]}).dropna().reset_index(drop=True)
    ema = lambda s, n: s.ewm(span=n, adjust=False).mean()
    df["ema20"] = ema(df.close, 20)
    df["ema20_slope"] = df.ema20 - df.ema20.shift(3)
    d = df.close.diff()
    up = d.clip(lower=0).ewm(alpha=1/14, adjust=False).mean()
    dn = (-d.clip(upper=0)).ewm(alpha=1/14, adjust=False).mean()
    df["rsi"] = 100 - 100 / (1 + up / dn.replace(0, np.nan))
    tr = pd.concat([df.high-df.low, (df.high-df.close.shift()).abs(),
                    (df.low-df.close.shift()).abs()], axis=1).max(axis=1)
    df["atr"] = tr.ewm(alpha=1/14, adjust=False).mean()
    m = df.set_index("ts").resample("15min").agg(
        open=("open","first"), high=("high","max"), low=("low","min"),
        close=("close","last")).dropna().reset_index()
    m["ema50"] = ema(m.close, 50); m["slope"] = m.ema50 - m.ema50.shift(3)
    upm, dnm = m.high.diff(), -m.low.diff()
    plus = pd.Series(np.where((upm>dnm)&(upm>0), upm, 0.0), index=m.index)
    minus = pd.Series(np.where((dnm>upm)&(dnm>0), dnm, 0.0), index=m.index)
    trm = pd.concat([m.high-m.low, (m.high-m.close.shift()).abs(),
                     (m.low-m.close.shift()).abs()], axis=1).max(axis=1)
    a = trm.ewm(alpha=1/14, adjust=False).mean()
    pdi = 100*plus.ewm(alpha=1/14, adjust=False).mean()/a
    mdi = 100*minus.ewm(alpha=1/14, adjust=False).mean()/a
    m["adx"] = (100*(pdi-mdi).abs()/(pdi+mdi).replace(0, np.nan)).ewm(alpha=1/14, adjust=False).mean()
    m["from"] = m.ts + pd.Timedelta(minutes=15)
    df = pd.merge_asof(df, m[["from","close","ema50","slope","adx"]].rename(
        columns={"close":"m15"}), left_on="ts", right_on="from", direction="backward")
    h = df.set_index("ts").resample("60min").agg(close=("close","last")).dropna().reset_index()
    h["h1_ema50"] = ema(h.close, 50); h["from_h"] = h.ts + pd.Timedelta(minutes=60)
    df = pd.merge_asof(df, h[["from_h","close","h1_ema50"]].rename(columns={"close":"h1"}),
        left_on="ts", right_on="from_h", direction="backward", suffixes=("","_h"))
    for mins, name in [(30, "m30"), (240, "h4")]:
        x = df.set_index("ts").resample(f"{mins}min").agg(close=("close","last")).dropna().reset_index()
        x[name+"_ema50"] = ema(x.close, 50); x["from_"+name] = x.ts + pd.Timedelta(minutes=mins)
        df = pd.merge_asof(df, x[["from_"+name,"close",name+"_ema50"]].rename(columns={"close":name}),
            left_on="ts", right_on="from_"+name, direction="backward", suffixes=("","_x"))
    df["local"] = df.ts.dt.tz_convert("Asia/Jerusalem")
    df["session"] = "24/5"
    for a_, b_ in BLACKOUT:
        df.loc[(df.local.dt.tz_localize(None) >= a_) &
               (df.local.dt.tz_localize(None) < b_), "session"] = ""
    df["range_hi"] = df.high.shift(1).rolling(12).max()
    df["range_lo"] = df.low.shift(1).rolling(12).min()
    df["vol_avg"] = df.volume.shift(1).rolling(20).mean()
    return df

def offset(df):
    cached = None
    try: cached = float(json.loads(Path("offset.json").read_text())["off"])
    except Exception: pass
    try:
        spot = float(requests.get("https://api.gold-api.com/price/XAU", timeout=10).json()["price"])
        off = float(df.close.iloc[-1]) - spot
        if -10 <= off <= 50 and (cached is None or abs(off - cached) <= 5):
            Path("offset.json").write_text(json.dumps({"off": off})); return off
    except Exception:
        pass
    if cached is not None: return cached
    raise RuntimeError("no valid Bybit offset")

def trend_signal(df, i):
    r, p = df.iloc[i], df.iloc[i-1]
    if not r.session or pd.isna(r.ema50) or r.adx < 28: return None
    body, rng = abs(r.close-r.open), max(r.high-r.low, 1e-9)
    buy = (r.m15 > r.ema50 + r.atr and r.slope > 0 and p.low <= p.ema20 + .15*p.atr
           and r.close > r.ema20 and r.close > p.high and 45 <= r.rsi <= 65
           and r.rsi > p.rsi and r.close > r.open and body >= .5*rng)
    sell = (r.m15 < r.ema50 - r.atr and r.slope < 0 and p.high >= p.ema20 - .15*p.atr
            and r.close < r.ema20 and r.close < p.low and 35 <= r.rsi <= 55
            and r.rsi < p.rsi and r.close < r.open and body >= .5*rng)
    return "BUY" if buy else "SELL" if sell else None

def impulse_signal(df, i):
    r = df.iloc[i]
    if not r.session or pd.isna(r.range_hi) or not r.vol_avg or r.adx < 20: return None
    if r.volume < 1.8 * r.vol_avg: return None
    body, rng = abs(r.close-r.open), max(r.high-r.low, 1e-9)
    buy = (r.m15 > r.ema50 and r.slope > 0 and r.close > r.range_hi
           and r.close > r.open and body >= .6*rng and 55 < r.rsi < 75)
    sell = (r.m15 < r.ema50 and r.slope < 0 and r.close < r.range_lo
            and r.close < r.open and body >= .6*rng and 25 < r.rsi < 45)
    return "BUY" if buy else "SELL" if sell else None

def momentum_signal(df, i):
    r, p = df.iloc[i], df.iloc[i-1]
    if not r.session or pd.isna(r.ema50) or not r.vol_avg or r.adx < 18: return None
    if r.volume < 1.5 * r.vol_avg: return None
    body, rng = abs(r.close-r.open), max(r.high-r.low, 1e-9)
    buy = (r.m15 > r.ema50 and r.slope > 0 and r.close > r.ema20 and r.ema20_slope > 0
           and r.close > p.high and 50 < r.rsi < 70 and r.close > r.open and body >= .5*rng)
    sell = (r.m15 < r.ema50 and r.slope < 0 and r.close < r.ema20 and r.ema20_slope < 0
            and r.close < p.low and 30 < r.rsi < 50 and r.close < r.open and body >= .5*rng)
    return "BUY" if buy else "SELL" if sell else None

def reversal_impulse(df, i):
    r = df.iloc[i]
    if not r.session or pd.isna(r.range_hi) or not r.vol_avg: return None
    if r.volume < 1.2 * r.vol_avg: return None
    body, rng = abs(r.close-r.open), max(r.high-r.low, 1e-9)
    if body < .4*rng or rng < r.atr: return None
    if r.close > r.range_hi and r.close > r.open and r.rsi < 78: return "BUY"
    if r.close < r.range_lo and r.close < r.open and r.rsi > 22: return "SELL"
    return None

M1_CACHE = {"t": 0, "side": None}
def m1_side():
    if time.time() - M1_CACHE["t"] < 240: return M1_CACHE["side"]
    side = None
    try:
        url = "https://query1.finance.yahoo.com/v8/finance/chart/GC%3DF?interval=1m&range=1d"
        r = requests.get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=20).json()
        q = r["chart"]["result"][0]["indicators"]["quote"][0]["close"]
        c = pd.Series([x for x in q if x])
        e = c.ewm(span=50, adjust=False).mean()
        side = "BUY" if c.iloc[-2] > e.iloc[-2] else "SELL"
    except Exception: pass
    M1_CACHE.update(t=time.time(), side=side); return side

def alignment(df, i, side):
    r = df.iloc[i]; sgn = 1 if side == "BUY" else -1
    checks = [m1_side() == side,
              (r.close - r.ema20) * sgn > 0,
              (r.m15 - r.ema50) * sgn > 0,
              (r.m30 - r.m30_ema50) * sgn > 0,
              (r.h1 - r.h1_ema50) * sgn > 0,
              (r.h4 - r.h4_ema50) * sgn > 0]
    return sum(checks), checks

def pick(df, i):
    t = trend_signal(df, i)
    im = impulse_signal(df, i) or reversal_impulse(df, i)
    mo = momentum_signal(df, i)
    if len({x for x in (t, im, mo) if x}) > 1: return None, None
    side, strat = ((t, "trend") if t else (im or mo, "impulse") if (im or mo) else (None, None))
    if not side: return None, None
    r = df.iloc[i]
    if abs(r.close - r.ema20) > (2.34 if strat == "impulse" else 1.3) * r.atr:
        return None, None
    if strat == "impulse":
        sgn = 1 if side == "BUY" else -1
        if not ((r.h1 - r.h1_ema50) * sgn > 0 and (r.h4 - r.h4_ema50) * sgn > 0):
            return None, None
        return side, strat
    n, checks = alignment(df, i, side)
    if not all(checks[1:]): return None, None
    return side, strat

def scores(df, i):
    r = df.iloc[i]
    b = sum([r.m15 > r.ema50, r.slope > 0, r.close > r.ema20, r.rsi > 50, r.close > r.open])
    s = sum([r.m15 < r.ema50, r.slope < 0, r.close < r.ema20, r.rsi < 50, r.close < r.open])
    return int(b), int(s)

def levels(df, i, side, entry, strategy):
    r, p = df.iloc[i], df.iloc[i-1]; s = 1 if side == "BUY" else -1
    if strategy == "impulse": risk = r.atr
    else:
        swing = min(p.low, r.low) if s == 1 else max(p.high, r.high)
        risk = min(max(abs(entry-swing), .8*r.atr), 1.6*r.atr)
    return entry - s*risk, entry + s*2*risk, risk

def card(df, i, side, entry, strategy):
    from PIL import Image, ImageDraw, ImageFont
    art_path = Path(__file__).with_name("assets") / ("IMG-20261221-WA3088.jpg" if side=="BUY" else "IMG-20261221-WA7728.jpg")
    sl, tp, risk = levels(df, i, side, entry, strategy)
    off, s = offset(df), 1 if side == "BUY" else -1
    def font(size):
        for n in ["/usr/share/fonts/truetype/dejavu/DejaVuSerif-Bold.ttf"]:
            try: return ImageFont.truetype(n, size)
            except Exception: pass
        return ImageFont.load_default()
    if art_path.exists():
        a = Image.open(art_path).convert("RGB"); a.thumbnail((1080,1080))
        img = Image.new("RGB",(1080,1750),(0,0,0)); img.paste(a,((1080-a.width)//2,0))
        d = ImageDraw.Draw(img)
        def c(y,t,size,fill):
            d.text((540,y),t,font=font(size),fill=fill,anchor="mm",stroke_width=3,stroke_fill=(0,0,0))
        lab = "ИМПУЛЬС " if strategy=="impulse" else ""
        c(1160,f"{lab}{side} · ВХОД {entry-off:.2f}",78,(212,175,55))
        c(1270,f"SL {sl-off:.2f}",72,(255,90,90))
        c(1380,f"TP1 {entry-off+s*risk:.2f}",72,(120,255,170))
        c(1490,f"TP2 {tp-off:.2f}",72,(120,255,170))
        c(1600,f"TP3 {entry-off+s*3*risk:.2f}",72,(120,255,170))
        path = Path(__file__).with_name("signal_card.png"); img.save(path); return path
    r = df.iloc[i]; W, H = 1000, 1400
    img = Image.new("RGB", (W, H), (5, 5, 8)); d = ImageDraw.Draw(img)
    gold, cream = (212, 175, 55), (245, 230, 190)
    accent = (46, 204, 113) if side == "BUY" else (255, 64, 64)
    for inset, wdt in [(24, 6), (48, 2), (70, 1)]:
        d.rectangle([inset, inset, W-inset, H-inset], outline=gold, width=wdt)
    def center(y, text, size, fill):
        d.text((W/2, y), text, font=font(size), fill=fill, anchor="mm")
    b, sell = scores(df, i); cx = W//2
    d.polygon([(cx-90,190),(cx-90,110),(cx-45,155),(cx,95),(cx+45,155),(cx+90,110),(cx+90,190)], fill=gold)
    d.rectangle([cx-90,190,cx+90,208], fill=gold)
    center(270, "GOLD AI PRO 25.0", 58, gold)
    center(370, ("ИМПУЛЬС · " if strategy == "impulse" else "") + side, 84, accent)
    center(450, f"BUY {b}/5 · SELL {sell}/5 · {r.local:%H:%M}", 36, cream)
    d.line([140, 520, W-140, 520], fill=gold, width=3)
    rows = [(f"ВХОД: {entry-off:.2f}", cream), (f"SL: {sl-off:.2f}", (255,110,110)),
            (f"TP1: {entry-off+s*risk:.2f}", (120,255,170)),
            (f"TP2: {tp-off:.2f}", (120,255,170)),
            (f"TP3: {entry-off+s*3*risk:.2f}", (120,255,170))]
    y = 640
    for text, col in rows:
        center(y, text, 66, col); y += 105
    lot = LOT/2 if strategy == "impulse" else LOT
    center(y+20, f"ЛОТ {lot:.2f} · РИСК ПО SL: {risk*lot*100:.0f}", 40, cream)
    center(H-90, "Цены под Bybit · цель TP3", 32, (150,150,150))
    path = Path(__file__).with_name("signal_card.png"); img.save(path); return path

def caption(df, i, side, entry, strategy):
    off = offset(df); sl, tp, risk = levels(df, i, side, entry, strategy)
    lab = "⚡ ИМПУЛЬС " if strategy == "impulse" else ""
    lot = LOT/2 if strategy == "impulse" else LOT
    s = 1 if side == "BUY" else -1
    return (f"{'🟢' if side=='BUY' else '🔴'} {lab}{side} XAUUSD.s · лот {lot:.2f}\n"
            f"Вход: {entry-off:.2f} · SL: {sl-off:.2f} · Цель TP3: {entry-off+s*3*risk:.2f}\n"
            f"TP1/TP2 не закрываем, держим до TP3 или стопа")

NEWS_FEEDS = ["https://www.forexlive.com/feed/news",
    "https://feeds.marketwatch.com/marketwatch/topstories/",
    "https://www.federalreserve.gov/feeds/press_all.xml"]
NEWS_WORDS = ("gold", "fed", "federal reserve", "cpi", "inflation", "jobs report",
              "nonfarm", "payroll", "interest rate", "powell", "dollar", "treasury",
              "fomc", "gdp", "pce", "unemployment")

def fetch_news(limit=8):
    import xml.etree.ElementTree as ET
    items = []
    for url in NEWS_FEEDS:
        try:
            r = requests.get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=15)
            root = ET.fromstring(r.content)
            for it in root.iter("item"):
                title = (it.findtext("title") or "").strip(); low = title.lower()
                junk = ("enforcement", "invites comment", "threshold", "former employee")
                if title and not any(j in low for j in junk) and any(w in low for w in NEWS_WORDS):
                    score = sum(w in low for w in ("gold", "cpi", "fomc", "powell",
                                "nonfarm", "payroll", "interest rate", "inflation"))
                    items.append((-score, title))
        except Exception:
            pass
    seen, out = set(), []
    for _, t in sorted(items):
        if t not in seen:
            seen.add(t); out.append(t)
    return out[:limit]

def news_text():
    items = fetch_news()
    if not items:
        return "📰 Важных новостей по золоту и доллару сейчас нет."
    return "📰 НОВОСТИ (золото / доллар / ФРС)\n" + "\n".join("• " + t for t in items)

def trend_text(df):
    r = df.iloc[-1]
    side = "вверх 🟢" if r.m15 > r.ema50 else "вниз 🔴"
    strength = "сильный" if r.adx >= 28 else "средний" if r.adx >= 20 else "слабый"
    b, sell = scores(df, len(df) - 1)
    ab, _ = alignment(df, len(df)-2, "BUY"); asell, _ = alignment(df, len(df)-2, "SELL")
    return (f"🔄 ТРЕНД M15: {side}, {strength} (ADX {r.adx:.0f})\n"
            f"Цена сейчас ≈ {r.close - offset(df):.2f} · EMA50 ≈ {r.ema50 - offset(df):.2f}\n"
            f"RSI {r.rsi:.0f} · BUY {b}/5 · SELL {sell}/5\n"
            f"Таймфреймы M1–H4: BUY {ab}/6 · SELL {asell}/6")

def why_text(df):
    i = len(df) - 2; r = df.iloc[i]; b, sell = scores(df, i)
    now_price = float(df.close.iloc[-1]) - offset(df)
    lines = ["❓ ПОЧЕМУ НЕТ СИГНАЛА",
             f"Цена сейчас ≈ {now_price:.2f} · сессия: {r.session or 'новостная пауза'}",
             f"Тренд M15: {'вверх' if r.m15 > r.ema50 else 'вниз'} · ADX {r.adx:.0f} (нужно 28, импульс 20)",
             f"RSI {r.rsi:.0f} · BUY {b}/5 · SELL {sell}/5"]
    ab, _ = alignment(df, i, "BUY"); asell, _ = alignment(df, i, "SELL")
    lines.append(f"Таймфреймы M1–H4: BUY {ab}/6 · SELL {asell}/6 (тренд: все M5–H4 в одну сторону)")
    if not r.session:
        lines.append("Причина: новостная пауза.")
    elif r.adx < 20:
        lines.append("Причина: тренд слабый. Ждём импульс с объёмом или усиление тренда.")
    elif r.adx < 28:
        lines.append("Причина: направление есть, но ADX ниже 28. Ждём силу тренда и откат к EMA20, возможен импульс с объёмом.")
    else:
        lines.append("Тренд сильный, ждём откат к EMA20 и подтверждающую свечу.")
    return "\n".join(lines)

def tg(method, **kw):
    return requests.post(f"{API}/{method}", json=kw, timeout=35).json()
def send(chat, text): tg("sendMessage", chat_id=chat, text=text, reply_markup=KEYS)
def photo(chat, path, cap):
    with open(path, "rb") as f:
        requests.post(f"{API}/sendPhoto", data={"chat_id": chat, "caption": cap},
                      files={"photo": f}, timeout=60)
def subs(): return set(json.loads(SUBS.read_text())) if SUBS.exists() else set()

def check(chat):
    try: df = fetch()
    except Exception:
        send(chat, "⚠️ Ошибка данных API. Сигнала нет, ждём свежие данные."); return
    if OPEN:
        send(chat, f"📌 Открыта сделка {OPEN['side']} от {OPEN['entry']-OPEN.get('off',0):.2f}. Ждём TP3/SL, новый сигнал не даём."); return
    i = len(df) - 2
    age = (pd.Timestamp.now(tz="UTC") - df.ts.iloc[i]).total_seconds() / 60
    if age > 20:
        b, s = scores(df, i)
        send(chat, f"Сейчас чистого сигнала нет (данные не свежие).\nBUY {b}/5 · SELL {s}/5"); return
    side, strat = pick(df, i)
    if not side:
        send(chat, why_text(df)); return
    entry = float(df.close.iloc[i])
    try: photo(chat, card(df, i, side, entry, strat), caption(df, i, side, entry, strat))
    except Exception: send(chat, caption(df, i, side, entry, strat))

OPEN = {}
JOURNAL = []
LOSS = {"streak": 0, "day": None}
STATE = Path(__file__).with_name("open_state.json")
def save_state():
    try: STATE.write_text(json.dumps({"open": OPEN, "journal": JOURNAL, "loss": LOSS}))
    except Exception: pass
def load_state():
    try:
        s = json.loads(STATE.read_text())
        OPEN.update(s.get("open") or {}); JOURNAL.extend(s.get("journal") or [])
        LOSS.update(s.get("loss") or {})
    except Exception: pass
def restore_open(df):
    cand, last_ts = None, None
    for i in range(max(2, len(df) - 300), len(df) - 1):
        side, strat = pick(df, i)
        if side and (last_ts is None or (df.ts.iloc[i] - last_ts).total_seconds() >= 3600):
            cand, last_ts = (i, side, strat), df.ts.iloc[i]
    if not cand: return
    i, side, strat = cand
    if (pd.Timestamp.now(tz="UTC") - df.ts.iloc[i]).total_seconds() > 6 * 3600: return
    entry = float(df.close.iloc[i]); sgn = 1 if side == "BUY" else -1
    sl, tp, risk = levels(df, i, side, entry, strat)
    trade = {"side": side, "entry": entry, "sl": sl, "tp1": entry + sgn * risk,
             "tp2": tp, "tp3": entry + sgn * 3 * risk, "hit": [],
             "off": offset(df), "since": str(df.ts.iloc[i])}
    for j in range(i + 1, len(df) - 1):
        r = df.iloc[j]
        if (sgn == 1 and r.low <= trade["sl"]) or (sgn == -1 and r.high >= trade["sl"]):
            return
        for name in ("tp1", "tp2", "tp3"):
            if name not in trade["hit"] and ((sgn == 1 and r.high >= trade[name])
                                             or (sgn == -1 and r.low <= trade[name])):
                trade["hit"].append(name)
                if name == "tp3": return
    OPEN.update(trade); save_state()
    print("Restored open trade:", side, entry, "hit:", trade["hit"])

def tp_card(title, side, price, entry):
    from PIL import Image, ImageDraw, ImageFont
    assets = Path(__file__).with_name("assets")
    if "СТОП" in title: src = assets / "IMG-20261221-WA6115.jpg"
    elif "ТРЕТИЙ" in title: src = assets / "IMG-20261221-WA2169.jpg"
    elif "ВТОРОЙ" in title: src = assets / "IMG-20261221-WA7383.jpg"
    else: src = assets / "IMG-20261221-WA3370.jpg"
    img = Image.new("RGB",(1080,1600),(0,0,0))
    if src.exists():
        a = Image.open(src).convert("RGB")
        if a.size == (1080, 1600): a = a.crop((0, 0, 1080, 1080))
        a.thumbnail((1080,1080))
        img.paste(a,((1080-a.width)//2,0))
    d = ImageDraw.Draw(img)
    def font(size):
        for n in ["/usr/share/fonts/truetype/dejavu/DejaVuSerif-Bold.ttf"]:
            try: return ImageFont.truetype(n,size)
            except Exception: pass
        return ImageFont.load_default()
    def center(y,text,size,fill):
        d.text((540,y),text,font=font(size),fill=fill,anchor="mm",stroke_width=3,stroke_fill=(0,0,0))
    words = title.split()
    if len(words) >= 3:
        center(1180," ".join(words[:2]),92,(212,175,55)); center(1295," ".join(words[2:]),92,(212,175,55))
    else:
        center(1230,title,110,(255,80,80))
    center(1430,f"{side} · {price:.2f}",84,(212,175,55))
    center(1530,f"Вход был: {entry:.2f}",48,(245,230,190))
    path = Path(__file__).with_name("tp_card.png"); img.save(path); return path

def check_tp(chats):
    if not OPEN: return
    df = fetch(); sgn = 1 if OPEN["side"]=="BUY" else -1
    titles = {"tp1":"ПЕРВЫЙ ТЕЙК ДОСТИГНУТ","tp2":"ВТОРОЙ ТЕЙК ДОСТИГНУТ","tp3":"ТРЕТИЙ ТЕЙК ДОСТИГНУТ"}
    since = OPEN.get("since")
    bars = df[df.ts > since].iloc[:-1] if since else df.iloc[-13:-1]
    events, done = [], False
    for _, r in bars.iterrows():
        if done: break
        for name in ("tp1","tp2","tp3"):
            if name not in OPEN["hit"] and ((sgn==1 and r.high>=OPEN[name]) or (sgn==-1 and r.low<=OPEN[name])):
                OPEN["hit"].append(name); JOURNAL.append(name.upper()); LOSS["streak"] = 0
                title = titles[name]
                if name in ("tp1", "tp2"):
                    title = titles[name] + " · ДЕРЖИМ ДО TP3"
                events.append((title, OPEN[name])); done = name == "tp3"
        if not done and ((sgn==1 and r.low<=OPEN["sl"]) or (sgn==-1 and r.high>=OPEN["sl"])):
            events.append(("СТОП-ЛОСС", OPEN["sl"])); done = True
            JOURNAL.append("SL"); LOSS["streak"] += 1
            LOSS["day"] = str(pd.Timestamp.now(tz="Asia/Jerusalem").date())
    if not done and since and (pd.Timestamp.now(tz="UTC") - pd.Timestamp(since)).total_seconds() > 8 * 3600:
        events.append(("ВРЕМЯ ВЫШЛО · ЗАКРЫТЬ", float(df.close.iloc[-1]))); done = True
        JOURNAL.append("TIME")
    if not events: return
    off = OPEN.get("off", 20.0)
    for title, price in events:
        cap = f"{title} · {OPEN['side']} XAUUSD.s · цена {price-off:.2f}"
        try: pic = tp_card(title, OPEN["side"], price-off, OPEN["entry"]-off)
        except Exception: pic = None
        for chat in chats:
            photo(chat, pic, cap) if pic else send(chat, cap)
    if done: OPEN.clear()
    save_state()

def auto():
    load_state()
    if not OPEN:
        try: restore_open(fetch())
        except Exception as e: print("restore error:", e)
    sent, day, count, last = set(), None, 0, None
    last_trend, seen_news = None, set()
    while True:
        try:
            now = pd.Timestamp.now(tz="Asia/Jerusalem")
            if day != now.date(): day, count, last = now.date(), 0, None
            if now.weekday() < 5 and now.minute % 5 == 4 and OPEN:
                chats_tp = subs()
                ce = os.environ.get("TELEGRAM_CHAT_ID") or os.environ.get("CHAT_ID")
                if ce: chats_tp.add(int(ce))
                check_tp(chats_tp)
            if now.weekday() < 5 and now.minute % 5 == 2:
                dfm = fetch(); rm = dfm.iloc[-2]
                trend_now = "BUY" if rm.m15 > rm.ema50 + .25*rm.atr else "SELL" if rm.m15 < rm.ema50 - .25*rm.atr else last_trend
                chats = subs()
                chat_env = os.environ.get("TELEGRAM_CHAT_ID") or os.environ.get("CHAT_ID")
                if chat_env: chats.add(int(chat_env))
                if last_trend and trend_now != last_trend and rm.adx >= 20:
                    for chat in chats:
                        send(chat, f"🔄 СМЕНА ТРЕНДА M15: теперь {trend_now} (ADX {rm.adx:.0f})\n" + trend_text(dfm))
                last_trend = trend_now
                fresh = [t for t in fetch_news(20) if t not in seen_news]
                if seen_news:
                    for title in fresh:
                        for chat in chats: send(chat, "📰 " + title)
                seen_news.update(fresh)
            if now.weekday() < 5 and now.minute % 5 == 3:
                dfp = fetch(); ip = len(dfp) - 2; rp = dfp.iloc[ip]
                bp, sp = scores(dfp, ip); keyp = f"pre_{now:%Y-%m-%d_%H}"
                if rp.adx >= 20 and max(bp, sp) >= 4 and keyp not in sent:
                    sent.add(keyp); chats = subs()
                    chat_env = os.environ.get("TELEGRAM_CHAT_ID") or os.environ.get("CHAT_ID")
                    if chat_env: chats.add(int(chat_env))
                    for chat in chats:
                        send(chat, "👀 ПОЧТИ СИГНАЛ: тренд усиливается, ждём подтверждение.\n" + why_text(dfp))
            if now.weekday() < 5 and now.minute % 5 == 1:
                df = fetch(); i = len(df)-2
                age = (pd.Timestamp.now(tz="UTC") - df.ts.iloc[i]).total_seconds()/60
                side, strat = pick(df, i); key = f"{df.ts.iloc[i]}_{side}_{strat}"
                gap_ok = last is None or (now - last).total_seconds() >= 3600
                loss_stop = LOSS["streak"] >= 3 and LOSS["day"] == str(now.date())
                if side and not OPEN and age <= 20 and key not in sent and count < 5 and gap_ok and not loss_stop:
                    sent.add(key); count += 1; last = now
                    entry = float(df.close.iloc[i])
                    sl_, tp_, risk_ = levels(df, i, side, entry, strat)
                    sgn_ = 1 if side=="BUY" else -1
                    OPEN.update({"side":side,"entry":entry,"sl":sl_,
                                 "tp1":entry+sgn_*risk_,"tp2":tp_,
                                 "tp3":entry+sgn_*3*risk_,"hit":[],"off":offset(df),
                                 "since":str(df.ts.iloc[i])}); save_state()
                    cap = caption(df, i, side, entry, strat)
                    try: pic = card(df, i, side, entry, strat)
                    except Exception: pic = None
                    chats = subs()
                    chat_env = os.environ.get("TELEGRAM_CHAT_ID") or os.environ.get("CHAT_ID")
                    if chat_env: chats.add(int(chat_env))
                    for chat in chats:
                        photo(chat, pic, cap) if pic else send(chat, cap)
        except Exception as e: print("auto error:", e)
        time.sleep(30)

def handle(chat, text):
    s = subs()
    if text == "/start":
        s.add(chat); SUBS.write_text(json.dumps(sorted(s)))
        send(chat, "🏆 GOLD AI PRO 25.0 включён.\nРабота 24/5, цель TP3.")
    elif text == "/stop":
        s.discard(chat); SUBS.write_text(json.dumps(sorted(s))); send(chat, "Выключено.")
    elif text in ("/signal", "📊 СИГНАЛ"): check(chat)
    elif text in ("/impulse", "🚀 ИМПУЛЬС"): check(chat)
    elif text in ("/price", "💰 ЦЕНА"):
        df = fetch(); send(chat, f"💰 Bybit XAUUSD.s ≈ {df.close.iloc[-1]-offset(df):.2f}")
    elif text in ("/status", "📡 СТАТУС"):
        df = fetch(); r = df.iloc[-1]; b, sell = scores(df, len(df)-1)
        ab, _ = alignment(df, len(df)-2, "BUY"); asell, _ = alignment(df, len(df)-2, "SELL")
        send(chat, f"📡 GOLD AI PRO 25.0\nЦена сейчас ≈ {r.close - offset(df):.2f}\n"
                   f"Тренд M15: {'вверх' if r.m15>r.ema50 else 'вниз'} (ADX {r.adx:.0f})\n"
                   f"RSI {r.rsi:.0f} · BUY {b}/5 · SELL {sell}/5\n"
                   f"Таймфреймы M1–H4: BUY {ab}/6 · SELL {asell}/6\n"
                   f"Сессия: {r.session or 'новостная пауза'}")
    elif text in ("/news", "📰 НОВОСТИ"): send(chat, news_text())
    elif text in ("/trend", "🔄 ТРЕНД"): send(chat, trend_text(fetch()))
    elif text in ("/why", "❓ ПОЧЕМУ НЕТ СИГНАЛА"): send(chat, why_text(fetch()))
    elif text in ("/stats", "📈 СТАТИСТИКА"):
        from collections import Counter
        c = Counter(JOURNAL)
        send(chat, f"📈 СТАТИСТИКА С ЗАПУСКА\nTP1: {c['TP1']} · TP2: {c['TP2']} · TP3: {c['TP3']}\n"
                   f"Стопов: {c['SL']} · По времени: {c['TIME']}\n"
                   f"Серия убытков: {LOSS['streak']}")
    else: send(chat, "Команды: /signal /impulse /price /status /news /trend /why /stats /stop")

def health():
    from http.server import BaseHTTPRequestHandler, HTTPServer
    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200); self.end_headers(); self.wfile.write(b"OK")
        def log_message(self, *a): pass
    HTTPServer(("0.0.0.0", int(os.environ.get("PORT", "10000"))), H).serve_forever()

if __name__ == "__main__":
    if not TOKEN: raise SystemExit("Set BOT_TOKEN in Render Environment.")
    threading.Thread(target=health, daemon=True).start()
    threading.Thread(target=auto, daemon=True).start()
    print("GOLD AI PRO 25.0 started"); off = None
    while True:
        try:
            r = requests.get(f"{API}/getUpdates", params={"timeout": 30, "offset": off}, timeout=40)
            for u in r.json().get("result", []):
                off = u["update_id"] + 1; m = u.get("message") or {}
                if m.get("chat") and m.get("text"):
                    try: handle(m["chat"]["id"], m["text"].strip())
                    except Exception as e:
                        print("handle error:", e)
                        send(m["chat"]["id"], "⚠️ Ошибка данных. Сигнала нет, попробуй через минуту.")
        except Exception as e:
            print("polling error:", e); time.sleep(5)
