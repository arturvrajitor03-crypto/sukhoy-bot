#!/usr/bin/env python3
# Telegram gold signal bot (compact, one file)
# pip install pandas numpy requests pillow
# 1) Paste your token below  2) python3 telegram_gold_bot_lite.py
import json, os, threading, time
from pathlib import Path
import numpy as np, pandas as pd, requests

TOKEN = (os.environ.get("TELEGRAM_BOT_TOKEN") or os.environ.get("BOT_TOKEN")
         or os.environ.get("TELEGRAM_TOKEN") or "")  # token in Render Environment, never in code
API = f"https://api.telegram.org/bot{TOKEN}"
LOT = 0.10
SUBS = Path(__file__).with_name("subs.json")
KEYS = {"keyboard": [[{"text": "📊 СИГНАЛ"}, {"text": "🚀 ИМПУЛЬС"}],
                     [{"text": "💰 ЦЕНА"}, {"text": "📡 СТАТУС"}],
                     [{"text": "📰 НОВОСТИ"}, {"text": "🔄 ТРЕНД"}],
                     [{"text": "❓ ПОЧЕМУ НЕТ СИГНАЛА"}]],
        "resize_keyboard": True}
BLACKOUT = [("2026-12-23 15:30", "2026-12-23 16:30"),
            ("2026-12-24 15:30", "2026-12-24 16:15"),
            ("2026-12-25 00:00", "2026-12-26 00:00"),
            ("2027-01-08 15:30", "2027-01-08 16:30"),
            ("2027-01-13 15:30", "2027-01-13 16:30"),
            ("2027-01-14 15:30", "2027-01-14 16:15"),
            ("2027-01-27 20:30", "2027-01-27 22:00"),
            ("2027-01-28 15:30", "2027-01-28 16:30")]

# ---------- market data ----------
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
    df["local"] = df.ts.dt.tz_convert("Asia/Jerusalem")
    mins = df.local.dt.hour*60 + df.local.dt.minute
    df["session"] = np.where((mins>=600)&(mins<780), "London",
                    np.where((mins>=960)&(mins<1140), "New York", ""))
    for a_, b_ in BLACKOUT:
        df.loc[(df.local.dt.tz_localize(None) >= a_) &
               (df.local.dt.tz_localize(None) < b_), "session"] = ""
    df["range_hi"] = df.high.shift(1).rolling(12).max()
    df["range_lo"] = df.low.shift(1).rolling(12).min()
    df["vol_avg"] = df.volume.shift(1).rolling(20).mean()
    return df

def offset(df):  # GC=F minus spot, to show Bybit prices
    try:
        spot = float(requests.get("https://api.gold-api.com/price/XAU", timeout=10).json()["price"])
        off = float(df.close.iloc[-1]) - spot
        if -10 <= off <= 50:
            Path("offset.json").write_text(json.dumps({"off": off})); return off
    except Exception:
        pass
    try:
        return float(json.loads(Path("offset.json").read_text())["off"])
    except Exception:
        return 20.0

# ---------- strategy ----------
def trend_signal(df, i):
    r, p = df.iloc[i], df.iloc[i-1]
    if not r.session or pd.isna(r.ema50) or r.adx < 30: return None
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


def pick(df, i):
    t, im, mo = trend_signal(df, i), impulse_signal(df, i), momentum_signal(df, i)
    if len({x for x in (t, im, mo) if x}) > 1: return None, None
    return (t, "trend") if t else (im or mo, "impulse") if (im or mo) else (None, None)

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

# ---------- card picture ----------
def card(df, i, side, entry, strategy):
    from PIL import Image, ImageDraw, ImageFont
    r = df.iloc[i]; sl, tp, risk = levels(df, i, side, entry, strategy)
    off, s = offset(df), 1 if side == "BUY" else -1
    W, H = 1000, 1400
    img = Image.new("RGB", (W, H), (5, 5, 8)); d = ImageDraw.Draw(img)
    gold, cream = (212, 175, 55), (245, 230, 190)
    accent = (46, 204, 113) if side == "BUY" else (255, 64, 64)
    for inset, wdt in [(24, 6), (48, 2), (70, 1)]:
        d.rectangle([inset, inset, W-inset, H-inset], outline=gold, width=wdt)
    def font(size, bold=True):
        names = ["/usr/share/fonts/truetype/dejavu/DejaVuSerif-Bold.ttf",
                 "C:/Windows/Fonts/georgiab.ttf", "/System/Library/Fonts/Supplemental/Georgia Bold.ttf"]
        for n in names:
            try: return ImageFont.truetype(n, size)
            except Exception: pass
        try: return ImageFont.load_default(size=size)
        except TypeError: return ImageFont.load_default()
    def center(y, text, size, fill):
        d.text((W/2, y), text, font=font(size), fill=fill, anchor="mm")
    b, sell = scores(df, i)
    cx = W//2
    d.polygon([(cx-90,190),(cx-90,110),(cx-45,155),(cx,95),(cx+45,155),(cx+90,110),(cx+90,190)], fill=gold)
    d.rectangle([cx-90,190,cx+90,208], fill=gold)
    center(270, "WALLY — XAUUSD", 58, gold)
    center(370, ("IMPULSE - " if strategy == "impulse" else "") + side, 84, accent)
    center(450, f"BUY {b}/5 · SELL {sell}/5 · {r.local:%H:%M}", 36, cream)
    d.line([140, 520, W-140, 520], fill=gold, width=3)
    rows = [(f"ENTRY: {entry-off:.2f}", cream), (f"SL: {sl-off:.2f}", (255,110,110)),
            (f"TP1: {entry-off+s*risk:.2f}", (120,255,170)),
            (f"TP2: {tp-off:.2f}", (120,255,170)),
            (f"TP3: {entry-off+s*3*risk:.2f}", (120,255,170))]
    y = 640
    for text, col in rows:
        center(y, text, 66, col); y += 105
    center(y+20, f"LOT {LOT:.2f} - RISK AT SL: {risk*LOT*100:.0f}", 40, cream)
    if strategy == "impulse":
        center(y+90, "early entry - half size", 34, gold)
    center(H-90, "Bybit prices - demo first", 32, (150,150,150))
    path = Path(__file__).with_name("signal_card.png"); img.save(path); return path

def caption(df, i, side, entry, strategy):
    off = offset(df); sl, tp, risk = levels(df, i, side, entry, strategy)
    lab = "⚡ ИМПУЛЬС " if strategy == "impulse" else ""
    return (f"{'🟢' if side=='BUY' else '🔴'} {lab}{side} XAUUSD.s\n"
            f"Вход: {entry-off:.2f} · SL: {sl-off:.2f} · TP2: {tp-off:.2f}")


# ---------- news (free RSS, no key needed) ----------
NEWS_FEEDS = [
    "https://www.forexlive.com/feed/news",
    "https://feeds.marketwatch.com/marketwatch/topstories/",
    "https://www.federalreserve.gov/feeds/press_all.xml",
]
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
                title = (it.findtext("title") or "").strip()
                low = title.lower()
                junk = ("enforcement", "invites comment", "threshold", "former employee")
                if title and not any(j in low for j in junk) and \
                        any(w in low for w in NEWS_WORDS):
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
    strength = "сильный" if r.adx >= 30 else "средний" if r.adx >= 20 else "слабый (флэт)"
    b, sell = scores(df, len(df) - 1)
    return (f"🔄 ТРЕНД M15: {side}, {strength} (ADX {r.adx:.0f})\n"
            f"Цена ≈ {r.close - offset(df):.2f} · EMA50 ≈ {r.ema50 - offset(df):.2f}\n"
            f"RSI {r.rsi:.0f} · BUY {b}/5 · SELL {sell}/5")


def why_text(df):
    i = len(df) - 2; r = df.iloc[i]
    b, sell = scores(df, i)
    lines = [f"❓ ПОЧЕМУ НЕТ СИГНАЛА",
             f"Цена ≈ {r.close - offset(df):.2f} · сессия: {r.session or 'вне сессий'}",
             f"Тренд M15: {'вверх' if r.m15 > r.ema50 else 'вниз'} · ADX {r.adx:.0f} (нужно 30, импульс 20)",
             f"RSI {r.rsi:.0f} · BUY {b}/5 · SELL {sell}/5"]
    if not r.session:
        lines.append("Причина: сейчас вне торговых сессий 10:00–13:00 и 16:00–19:00.")
    elif r.adx < 20:
        lines.append("Причина: тренд слишком слабый, рынок во флэте. Ждём усиления.")
    elif r.adx < 30:
        lines.append("Причина: тренд есть, но не сильный. Основной сигнал ждёт ADX 30, возможен только импульс с объёмом.")
    else:
        lines.append("Тренд сильный, ждём откат к EMA20 и подтверждающую свечу.")
    return "\n".join(lines)

# ---------- telegram ----------
def tg(method, **kw):
    return requests.post(f"{API}/{method}", json=kw, timeout=35).json()
def send(chat, text): tg("sendMessage", chat_id=chat, text=text, reply_markup=KEYS)
def photo(chat, path, cap):
    with open(path, "rb") as f:
        requests.post(f"{API}/sendPhoto", data={"chat_id": chat, "caption": cap},
                      files={"photo": f}, timeout=60)
def subs(): return set(json.loads(SUBS.read_text())) if SUBS.exists() else set()

def check(chat, only=None):
    df = fetch(); i = len(df) - 2
    age = (pd.Timestamp.now(tz="UTC") - df.ts.iloc[i]).total_seconds() / 60
    if age > 20:  # weekend / stale data: never present an old bar as a signal
        b, s = scores(df, i)
        send(chat, f"Сейчас чистого сигнала нет (данные не свежие).\nBUY {b}/5 · SELL {s}/5"); return
    if only == "trend": side, strat = trend_signal(df, i), "trend"
    elif only == "impulse": side, strat = impulse_signal(df, i), "impulse"
    else: side, strat = pick(df, i)
    if not side:
        b, s = scores(df, i)
        send(chat, f"Сейчас чистого сигнала нет.\nBUY {b}/5 · SELL {s}/5"); return
    entry = float(df.close.iloc[i])
    try: photo(chat, card(df, i, side, entry, strat), caption(df, i, side, entry, strat))
    except Exception: send(chat, caption(df, i, side, entry, strat))

def auto():
    sent, day, count, last = set(), None, 0, None
    last_trend, seen_news = None, set()
    while True:
        try:
            now = pd.Timestamp.now(tz="Asia/Jerusalem"); mins = now.hour*60+now.minute
            if day != now.date(): day, count, last = now.date(), 0, None
            # 24/5 monitoring: trend change + important news alerts
            if now.weekday() < 5 and now.minute % 5 == 2:
                dfm = fetch(); rm = dfm.iloc[-2]  # closed bar
                trend_now = "BUY" if rm.m15 > rm.ema50 + .25*rm.atr else "SELL" if rm.m15 < rm.ema50 - .25*rm.atr else last_trend
                chats = subs()
                chat_env = os.environ.get("TELEGRAM_CHAT_ID") or os.environ.get("CHAT_ID")
                if chat_env:
                    chats.add(int(chat_env))
                if last_trend and trend_now != last_trend and rm.adx >= 20:
                    for chat in chats:
                        send(chat, f"🔄 СМЕНА ТРЕНДА M15: теперь {trend_now} "
                                   f"(ADX {rm.adx:.0f})\n" + trend_text(dfm))
                last_trend = trend_now
                fresh = [t for t in fetch_news(20) if t not in seen_news]
                if seen_news:  # first fetch after start only seeds, sends nothing
                    for title in fresh:
                        for chat in chats:
                            send(chat, "📰 " + title)
                seen_news.update(fresh)
            if now.weekday() < 5 and now.minute % 5 == 3 and (600 <= mins <= 780 or 960 <= mins <= 1140):
                dfp = fetch(); ip = len(dfp) - 2; rp = dfp.iloc[ip]
                bp, sp = scores(dfp, ip)
                keyp = f"pre_{now:%Y-%m-%d_%H}"
                if rp.adx >= 20 and max(bp, sp) >= 4 and keyp not in sent:
                    sent.add(keyp)
                    chats = subs()
                    chat_env = os.environ.get("TELEGRAM_CHAT_ID") or os.environ.get("CHAT_ID")
                    if chat_env: chats.add(int(chat_env))
                    for chat in chats:
                        send(chat, "👀 ПОЧТИ СИГНАЛ: тренд усиливается, ждём подтверждение.\n" + why_text(dfp))
            if now.weekday() < 5 and now.minute % 5 == 1 and (600 <= mins <= 790 or 960 <= mins <= 1150):
                df = fetch(); i = len(df)-2
                age = (pd.Timestamp.now(tz="UTC") - df.ts.iloc[i]).total_seconds()/60
                side, strat = pick(df, i); key = f"{df.ts.iloc[i]}_{side}_{strat}"
                gap_ok = last is None or (now - last).total_seconds() >= 3600
                if side and age <= 20 and key not in sent and count < 5 and gap_ok:
                    sent.add(key); count += 1; last = now
                    entry = float(df.close.iloc[i])
                    cap = caption(df, i, side, entry, strat)
                    try: pic = card(df, i, side, entry, strat)
                    except Exception: pic = None
                    chats = subs()
                    chat_env = os.environ.get("TELEGRAM_CHAT_ID") or os.environ.get("CHAT_ID")
                    if chat_env:
                        chats.add(int(chat_env))
                    for chat in chats:
                        photo(chat, pic, cap) if pic else send(chat, cap)
        except Exception as e: print("auto error:", e)
        time.sleep(30)

def handle(chat, text):
    s = subs()
    if text == "/start":
        s.add(chat); SUBS.write_text(json.dumps(sorted(s)))
        send(chat, "🔔 Автосигналы по золоту включены.\nПн–пт 10:00–13:00 и 16:00–19:00.")
    elif text == "/stop":
        s.discard(chat); SUBS.write_text(json.dumps(sorted(s))); send(chat, "Выключено.")
    elif text in ("/signal", "📊 СИГНАЛ"): check(chat, "trend")
    elif text in ("/impulse", "🚀 ИМПУЛЬС"): check(chat, "impulse")
    elif text in ("/price", "💰 ЦЕНА"):
        df = fetch(); send(chat, f"💰 Bybit XAUUSD.s ≈ {df.close.iloc[-1]-offset(df):.2f}")
    elif text in ("/status", "📡 СТАТУС"):
        df = fetch(); r = df.iloc[-1]; b, sell = scores(df, len(df)-1)
        send(chat, f"📡 Тренд M15: {'вверх' if r.m15>r.ema50 else 'вниз'} (ADX {r.adx:.0f})\n"
                   f"RSI {r.rsi:.0f} · BUY {b}/5 · SELL {sell}/5\n"
                   f"Сессия: {r.session or 'вне торговых часов'}")
    elif text in ("/news", "📰 НОВОСТИ"): send(chat, news_text())
    elif text in ("/trend", "🔄 ТРЕНД"): send(chat, trend_text(fetch()))
    elif text in ("/why", "❓ ПОЧЕМУ НЕТ СИГНАЛА"): send(chat, why_text(fetch()))
    else: send(chat, "Команды: /signal /impulse /price /status /news /trend /stop")

def health():  # Render Web Service must listen on $PORT, else deploy fails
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
    print("Bot started"); off = None
    while True:
        try:
            r = requests.get(f"{API}/getUpdates", params={"timeout": 30, "offset": off}, timeout=40)
            for u in r.json().get("result", []):
                off = u["update_id"] + 1; m = u.get("message") or {}
                if m.get("chat") and m.get("text"): handle(m["chat"]["id"], m["text"].strip())
        except Exception as e:
            print("polling error:", e); time.sleep(5)
