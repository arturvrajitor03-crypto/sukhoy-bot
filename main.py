#!/usr/bin/env python3
# GOLD AI PRO 18.0 — improved market filters, unchanged Telegram/card design
# Python 3.11 | requirements: requests, pandas, numpy, Pillow
# IMPORTANT: Public Bybit XAUUSDT perpetual candles are a reference market,
# NOT the exact Bybit TradFi CFD symbol XAUUSD.s. Signals are advisory only.

import json, os, threading, time, logging
from pathlib import Path
from datetime import datetime, timezone
import numpy as np
import pandas as pd
import requests

TOKEN = (os.environ.get("BOT_TOKEN") or os.environ.get("TELEGRAM_BOT_TOKEN")
         or os.environ.get("TELEGRAM_TOKEN") or "")
API = f"https://api.telegram.org/bot{TOKEN}"
LOT = float(os.environ.get("LOT", "0.10"))
SUBS = Path(__file__).with_name("subs.json")
STATE = Path(__file__).with_name("state.json")
BYBIT_URLS = ["https://api.bybit.com", "https://api.bytick.com"]
SYMBOL = os.environ.get("BYBIT_SYMBOL", "XAUUSDT")
CATEGORY = os.environ.get("BYBIT_CATEGORY", "linear")
SCAN_SECONDS = int(os.environ.get("SCAN_SECONDS", "30"))
MAX_SIGNAL_AGE_MIN = 12
MIN_ADX = 18
MIN_RR = 1.6
MAX_DAILY_SIGNALS = 8
COOLDOWN_MIN = 45
LOSS_LIMIT = 2
KEYS = {"keyboard": [[{"text": "📊 СИГНАЛ"}, {"text": "🚀 ИМПУЛЬС"}],
                     [{"text": "💰 ЦЕНА"}, {"text": "📡 СТАТУС"}],
                     [{"text": "📰 НОВОСТИ"}, {"text": "🔄 ТРЕНД"}],
                     [{"text": "❓ ПОЧЕМУ НЕТ СИГНАЛА"}, {"text": "📈 СТАТИСТИКА"}]],
        "resize_keyboard": True}
# Blackout times Israel local. Review/update these manually for each major release.
BLACKOUT = [("2026-12-23 15:00", "2026-12-23 16:30"),
            ("2026-12-24 15:00", "2026-12-24 16:15"),
            ("2026-12-25 00:00", "2026-12-26 00:00"),
            ("2027-01-08 15:00", "2027-01-08 16:30"),
            ("2027-01-13 15:00", "2027-01-13 16:30"),
            ("2027-01-14 15:00", "2027-01-14 16:15"),
            ("2027-01-27 20:30", "2027-01-27 22:00"),
            ("2027-01-28 15:00", "2027-01-28 16:30")]

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
SESSION = requests.Session()
SESSION.headers.update({"User-Agent": "GOLD-AI-PRO/18.0", "Accept": "application/json"})
JOURNAL = []
OPEN = {}
LOSS = {"streak": 0, "day": None}
LAST_SIGNAL = None
DAY_COUNT = 0
DAY = None
SENT_KEYS = set()

def bybit_get(path, params):
    errors = []
    for base in BYBIT_URLS:
        try:
            r = SESSION.get(base + path, params=params, timeout=15)
            if r.status_code in (403, 451):
                errors.append(f"{base}: HTTP {r.status_code} (региональный/API блок)")
                continue
            r.raise_for_status()
            j = r.json()
            if j.get("retCode") != 0:
                errors.append(f"{base}: {j.get('retMsg','API error')}")
                continue
            return j["result"]
        except Exception as e:
            errors.append(f"{base}: {e}")
    raise RuntimeError("Bybit market data unavailable: " + " | ".join(errors))

def fetch_raw(interval="5", limit=1000):
    result = bybit_get("/v5/market/kline",
        {"category": CATEGORY, "symbol": SYMBOL, "interval": interval, "limit": limit})
    rows = result.get("list", [])
    if not rows: raise RuntimeError("Bybit вернул пустой список свечей.")
    # Bybit rows: start, open, high, low, close, volume, turnover; newest first
    df = pd.DataFrame(rows, columns=["start","open","high","low","close","volume","turnover"])
    for c in ["open","high","low","close","volume"]:
        df[c] = pd.to_numeric(df[c], errors="coerce")
    df["ts"] = pd.to_datetime(pd.to_numeric(df.start), unit="ms", utc=True)
    df = df[["ts","open","high","low","close","volume"]].dropna()
    return df.sort_values("ts").drop_duplicates("ts").reset_index(drop=True)

def ema(s, n): return s.ewm(span=n, adjust=False).mean()

def add_indicators(df):
    df = df.copy()
    df["ema20"] = ema(df.close, 20)
    df["ema50"] = ema(df.close, 50)
    df["ema200"] = ema(df.close, 200)
    df["ema20_slope"] = df.ema20 - df.ema20.shift(4)
    df["ema50_slope"] = df.ema50 - df.ema50.shift(5)
    delta = df.close.diff()
    gain = delta.clip(lower=0).ewm(alpha=1/14, adjust=False).mean()
    loss = (-delta.clip(upper=0)).ewm(alpha=1/14, adjust=False).mean()
    df["rsi"] = 100 - 100/(1 + gain/loss.replace(0, np.nan))
    prev = df.close.shift()
    tr = pd.concat([df.high-df.low, (df.high-prev).abs(), (df.low-prev).abs()], axis=1).max(axis=1)
    df["atr"] = tr.ewm(alpha=1/14, adjust=False).mean()
    # Directional movement / ADX
    up, down = df.high.diff(), -df.low.diff()
    plus = pd.Series(np.where((up > down) & (up > 0), up, 0.0), index=df.index)
    minus = pd.Series(np.where((down > up) & (down > 0), down, 0.0), index=df.index)
    pdi = 100*plus.ewm(alpha=1/14, adjust=False).mean()/df.atr.replace(0,np.nan)
    mdi = 100*minus.ewm(alpha=1/14, adjust=False).mean()/df.atr.replace(0,np.nan)
    dx = 100*(pdi-mdi).abs()/(pdi+mdi).replace(0,np.nan)
    df["adx"] = dx.ewm(alpha=1/14, adjust=False).mean()
    df["range_hi"] = df.high.shift(1).rolling(20).max()
    df["range_lo"] = df.low.shift(1).rolling(20).min()
    df["vol_avg"] = df.volume.shift(1).rolling(20).mean()
    df["local"] = df.ts.dt.tz_convert("Asia/Jerusalem")
    df["session"] = "24/5"
    for a,b in BLACKOUT:
        df.loc[(df.local.dt.tz_localize(None)>=a)&(df.local.dt.tz_localize(None)<b),"session"] = ""
    return df

def make_tf(df, minutes, prefix):
    x = df.set_index("ts").resample(f"{minutes}min").agg(
        open=("open","first"), high=("high","max"), low=("low","min"),
        close=("close","last"), volume=("volume","sum")).dropna().reset_index()
    x = add_indicators(x)
    x["available_at"] = x.ts + pd.Timedelta(minutes=minutes)
    cols = ["available_at","close","ema20","ema50","ema200","ema50_slope","rsi","adx","atr"]
    return x[cols].rename(columns={c:prefix+c for c in cols if c!="available_at"})

def fetch():
    # Fetch each timeframe separately so the H1 EMA200 has enough history.
    raw5 = fetch_raw("5", 1000)
    raw15 = fetch_raw("15", 300)
    raw60 = fetch_raw("60", 300)
    df = add_indicators(raw5)
    m15 = add_indicators(raw15)
    h1 = add_indicators(raw60)
    # Only completed higher-timeframe candles may confirm a 5m setup.
    m15["available_at"] = m15.ts + pd.Timedelta(minutes=15)
    h1["available_at"] = h1.ts + pd.Timedelta(minutes=60)
    cols = ["available_at","close","ema20","ema50","ema200","ema50_slope","rsi","adx","atr"]
    m15 = m15[cols].rename(columns={c:"m15_"+c for c in cols if c!="available_at"})
    h1 = h1[cols].rename(columns={c:"h1_"+c for c in cols if c!="available_at"})
    df = pd.merge_asof(df, m15, left_on="ts", right_on="available_at", direction="backward")
    df = pd.merge_asof(df, h1, left_on="ts", right_on="available_at", direction="backward")
    # Candle timestamp is start-time; use only closed 5m candle for signal.
    df["closed_at"] = df.ts + pd.Timedelta(minutes=5)
    return df

def market_age(df, i):
    return (pd.Timestamp.now(tz="UTC") - df.closed_at.iloc[i]).total_seconds()/60

def trend_bias(r):
    bull = (r.h1_close > r.h1_ema50 > r.h1_ema200 and r.h1_ema50_slope > 0
            and r.m15_close > r.m15_ema50 and r.m15_ema50_slope > 0)
    bear = (r.h1_close < r.h1_ema50 < r.h1_ema200 and r.h1_ema50_slope < 0
            and r.m15_close < r.m15_ema50 and r.m15_ema50_slope < 0)
    return "BUY" if bull else "SELL" if bear else "NEUTRAL"

def score_market(df, i):
    r, p = df.iloc[i], df.iloc[i-1]
    if pd.isna(r.h1_ema200) or pd.isna(r.m15_ema200) or pd.isna(r.atr) or r.atr <= 0:
        return 0, 0
    b = sum([r.h1_close>r.h1_ema50, r.h1_ema50>r.h1_ema200,
             r.m15_close>r.m15_ema50, r.close>r.ema20, r.ema20_slope>0,
             r.rsi>50, r.close>r.open])
    s = sum([r.h1_close<r.h1_ema50, r.h1_ema50<r.h1_ema200,
             r.m15_close<r.m15_ema50, r.close<r.ema20, r.ema20_slope<0,
             r.rsi<50, r.close<r.open])
    return int(b), int(s)

def detect_signal(df, i, impulse=False):
    r, p = df.iloc[i], df.iloc[i-1]
    if not r.session: return None, "news/session pause"
    if market_age(df,i) > MAX_SIGNAL_AGE_MIN: return None, "stale candle"
    if pd.isna(r.h1_ema200) or pd.isna(r.m15_ema200) or pd.isna(r.atr): return None, "not enough history"
    if r.atr <= 0 or r.adx < MIN_ADX or r.m15_adx < MIN_ADX: return None, "weak trend / range"
    bias = trend_bias(r)
    body, rng = abs(r.close-r.open), max(r.high-r.low, 1e-9)
    # Avoid chasing an extended candle too far from EMA20
    stretch = abs(r.close-r.ema20)/r.atr
    if stretch > 1.45: return None, "price stretched from EMA20"
    # Entry setup: trend alignment + pullback near EMA20 + confirmation close.
    pullback_buy = p.low <= p.ema20 + .25*p.atr and p.close >= p.ema50-.25*p.atr
    pullback_sell = p.high >= p.ema20 - .25*p.atr and p.close <= p.ema50+.25*p.atr
    confirm_buy = r.close > p.high and r.close > r.open and body >= .42*rng and r.rsi >= 51
    confirm_sell = r.close < p.low and r.close < r.open and body >= .42*rng and r.rsi <= 49
    buy = bias=="BUY" and pullback_buy and confirm_buy and 50 <= r.rsi <= 68
    sell = bias=="SELL" and pullback_sell and confirm_sell and 32 <= r.rsi <= 50
    if impulse:
        # Breakout only if it closes outside prior 20-bar range, with trend confirmation.
        buy = (bias=="BUY" and r.close>r.range_hi and r.close>r.open
               and body>=.60*rng and r.rsi<74 and r.volume>=1.5*r.vol_avg
               and stretch<=1.65)
        sell = (bias=="SELL" and r.close<r.range_lo and r.close<r.open
                and body>=.60*rng and r.rsi>26 and r.volume>=1.5*r.vol_avg
                and stretch<=1.65)
    if buy and sell: return None, "conflicting conditions"
    if buy: return "BUY", "trend pullback" if not impulse else "confirmed breakout"
    if sell: return "SELL", "trend pullback" if not impulse else "confirmed breakout"
    return None, "no confirmed setup"

def levels(df, i, side, entry, strategy="trend"):
    r, p = df.iloc[i], df.iloc[i-1]
    sign = 1 if side=="BUY" else -1
    atr = float(r.atr)
    # Structure stop: beyond nearby swing, with ATR floor/cap
    if sign==1: swing = min(float(p.low), float(r.low)) - .12*atr
    else: swing = max(float(p.high), float(r.high)) + .12*atr
    raw = abs(entry-swing)
    risk = max(1.05*atr, raw)
    risk = min(risk, 2.1*atr)
    sl = entry-sign*risk
    tp1 = entry+sign*1.0*risk
    tp2 = entry+sign*2.0*risk
    tp3 = entry+sign*3.0*risk
    return sl,tp1,tp2,tp3,risk

def scores(df,i):
    b,s = score_market(df,i)
    return b,s

def offset(df):
    # Price is already Bybit XAUUSDT reference. No fabricated offset applied.
    return 0.0

def card(df, i, side, entry, strategy):
    from PIL import Image, ImageDraw, ImageFont
    art_path = Path(__file__).with_name("assets") / ("IMG-20261221-WA3088.jpg" if side=="BUY" else "IMG-20261221-WA7728.jpg")
    sl,tp1,tp2,tp3,risk = levels(df,i,side,entry,strategy)
    def font(size):
        for n in ["/usr/share/fonts/truetype/dejavu/DejaVuSerif-Bold.ttf"]:
            try: return ImageFont.truetype(n,size)
            except Exception: pass
        return ImageFont.load_default()
    if art_path.exists():
        a=Image.open(art_path).convert("RGB"); a.thumbnail((1080,1080))
        img=Image.new("RGB",(1080,1750),(0,0,0)); img.paste(a,((1080-a.width)//2,0)); d=ImageDraw.Draw(img)
        def c(y,t,size,fill): d.text((540,y),t,font=font(size),fill=fill,anchor="mm",stroke_width=3,stroke_fill=(0,0,0))
        lab="ИМПУЛЬС " if strategy=="impulse" else ""
        c(1160,f"{lab}{side} · ВХОД {entry:.2f}",78,(212,175,55))
        c(1270,f"SL {sl:.2f}",72,(255,90,90))
        c(1380,f"TP1 {tp1:.2f}",72,(120,255,170))
        c(1490,f"TP2 {tp2:.2f}",72,(120,255,170))
        c(1600,f"TP3 {tp3:.2f}",72,(120,255,170))
        path=Path(__file__).with_name("signal_card.png"); img.save(path); return path
    W,H=1000,1400; img=Image.new("RGB",(W,H),(5,5,8)); d=ImageDraw.Draw(img)
    gold,cream=(212,175,55),(245,230,190); accent=(46,204,113) if side=="BUY" else (255,64,64)
    for inset,wdt in [(24,6),(48,2),(70,1)]: d.rectangle([inset,inset,W-inset,H-inset],outline=gold,width=wdt)
    def center(y,text,size,fill): d.text((W/2,y),text,font=font(size),fill=fill,anchor="mm")
    b,s=scores(df,i); cx=W//2
    d.polygon([(cx-90,190),(cx-90,110),(cx-45,155),(cx,95),(cx+45,155),(cx+90,110),(cx+90,190)],fill=gold)
    d.rectangle([cx-90,190,cx+90,208],fill=gold)
    center(270,"СУХОЙ · XAUUSD",58,gold)
    center(370,("ИМПУЛЬС · " if strategy=="impulse" else "")+side,84,accent)
    center(450,f"BUY {b}/7 · SELL {s}/7 · {df.iloc[i].local:%H:%M}",36,cream)
    d.line([140,520,W-140,520],fill=gold,width=3)
    rows=[(f"ВХОД: {entry:.2f}",cream),(f"SL: {sl:.2f}",(255,110,110)),
          (f"TP1: {tp1:.2f}",(120,255,170)),(f"TP2: {tp2:.2f}",(120,255,170)),
          (f"TP3: {tp3:.2f}",(120,255,170))]
    y=640
    for text,col in rows: center(y,text,66,col); y+=105
    center(y+20,f"ЛОТ {LOT:.2f} · РИСК ПО SL: {risk*LOT*100:.0f}",40,cream)
    center(H-90,"Bybit XAUUSDT reference · CFD XAUUSD.s may differ",24,(150,150,150))
    path=Path(__file__).with_name("signal_card.png"); img.save(path); return path

def caption(df,i,side,entry,strategy):
    sl,tp1,tp2,tp3,risk=levels(df,i,side,entry,strategy)
    lab="⚡ ИМПУЛЬС " if strategy=="impulse" else ""
    return (f"{'🟢' if side=='BUY' else '🔴'} {lab}{side} XAUUSD.s\n"
            f"Источник: Bybit {SYMBOL} (референс, CFD может отличаться)\n"
            f"Вход: {entry:.2f} · SL: {sl:.2f} · TP1: {tp1:.2f} · TP2: {tp2:.2f} · TP3: {tp3:.2f}")

NEWS_FEEDS=["https://www.forexlive.com/feed/news","https://feeds.marketwatch.com/marketwatch/topstories/",
"https://www.federalreserve.gov/feeds/press_all.xml"]
NEWS_WORDS=("gold","fed","federal reserve","cpi","inflation","jobs report","nonfarm","payroll",
"interest rate","powell","dollar","treasury","fomc","gdp","pce","unemployment")

def fetch_news(limit=8):
    import xml.etree.ElementTree as ET
    items=[]
    for url in NEWS_FEEDS:
        try:
            root=ET.fromstring(SESSION.get(url,timeout=12).content)
            for it in root.iter("item"):
                title=(it.findtext("title") or "").strip(); low=title.lower()
                junk=("enforcement","invites comment","threshold","former employee")
                if title and not any(j in low for j in junk) and any(w in low for w in NEWS_WORDS):
                    score=sum(w in low for w in ("gold","cpi","fomc","powell","nonfarm","payroll","interest rate","inflation"))
                    items.append((-score,title))
        except Exception: pass
    seen,out=set(),[]
    for _,t in sorted(items):
        if t not in seen: seen.add(t); out.append(t)
    return out[:limit]

def news_text():
    items=fetch_news()
    return "📰 ВАЖНЫЕ НОВОСТИ\n"+("\n".join("• "+t for t in items) if items else "Новостей не удалось получить.")

def trend_text(df):
    r=df.iloc[-2]; bias=trend_bias(r); strength="сильный" if r.adx>=25 else "средний" if r.adx>=18 else "слабый/флэт"
    b,s=scores(df,len(df)-2)
    return (f"🔄 ТРЕНД M15/H1: {bias} · {strength}\nЦена ≈ {r.close:.2f} · EMA20 {r.ema20:.2f} · EMA50 M15 {r.m15_ema50:.2f}\n"
            f"ADX M5 {r.adx:.0f} / M15 {r.m15_adx:.0f} · RSI {r.rsi:.0f} · BUY {b}/7 · SELL {s}/7")

def why_text(df):
    i=len(df)-2; r=df.iloc[i]; side,reason=detect_signal(df,i)
    b,s=scores(df,i)
    return (f"❓ ПОЧЕМУ НЕТ СИГНАЛА\nЦена {r.close:.2f} · свеча {market_age(df,i):.1f} мин\n"
            f"Тренд H1/M15: {trend_bias(r)} · ADX M5/M15 {r.adx:.0f}/{r.m15_adx:.0f}\n"
            f"RSI {r.rsi:.0f} · BUY {b}/7 · SELL {s}/7\nПричина: {reason}")

def tg(method,**kw):
    r=SESSION.post(f"{API}/{method}",json=kw,timeout=35); r.raise_for_status(); return r.json()
def send(chat,text): tg("sendMessage",chat_id=chat,text=text,reply_markup=KEYS)
def photo(chat,path,cap):
    with open(path,"rb") as f:
        SESSION.post(f"{API}/sendPhoto",data={"chat_id":chat,"caption":cap},
                     files={"photo":f},timeout=60).raise_for_status()
def subs(): return set(json.loads(SUBS.read_text())) if SUBS.exists() else set()

def chats_all():
    chats=subs()
    x=os.environ.get("TELEGRAM_CHAT_ID") or os.environ.get("CHAT_ID")
    if x:
        try: chats.add(int(x))
        except ValueError: pass
    return chats

def check(chat, impulse=False):
    df=fetch(); i=len(df)-2
    if market_age(df,i)>MAX_SIGNAL_AGE_MIN:
        send(chat,"⏳ Свеча устарела. Сигнала нет — жду свежие данные."); return
    side,reason=detect_signal(df,i,impulse=impulse)
    if not side:
        b,s=scores(df,i); send(chat,f"Сейчас чистого сигнала нет.\nBUY {b}/7 · SELL {s}/7\nПричина: {reason}"); return
    entry=float(df.close.iloc[i]); strat="impulse" if impulse else "trend"
    sl,tp1,tp2,tp3,risk=levels(df,i,side,entry,strat)
    rr=abs(tp2-entry)/abs(entry-sl)
    if rr<MIN_RR:
        send(chat,f"WAIT — соотношение риск/прибыль недостаточное ({rr:.2f})."); return
    try: photo(chat,card(df,i,side,entry,strat),caption(df,i,side,entry,strat))
    except Exception as e: logging.exception("card/send failed"); send(chat,caption(df,i,side,entry,strat))

def tp_card(title,side,price,entry):
    from PIL import Image,ImageDraw,ImageFont
    assets=Path(__file__).with_name("assets")
    if "СТОП" in title: src=assets/"IMG-20261221-WA6115.jpg"
    elif "ТРЕТИЙ" in title: src=assets/"IMG-20261221-WA2169.jpg"
    elif "ВТОРОЙ" in title: src=assets/"IMG-20261221-WA7383.jpg"
    else: src=assets/"IMG-20261221-WA3370.jpg"
    img=Image.new("RGB",(1080,1600),(0,0,0))
    if src.exists():
        a=Image.open(src).convert("RGB")
        if a.size==(1080,1600): a=a.crop((0,0,1080,1080))
        a.thumbnail((1080,1080)); img.paste(a,((1080-a.width)//2,0))
    d=ImageDraw.Draw(img)
    def font(size):
        try: return ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSerif-Bold.ttf",size)
        except Exception: return ImageFont.load_default()
    def center(y,text,size,fill): d.text((540,y),text,font=font(size),fill=fill,anchor="mm",stroke_width=3,stroke_fill=(0,0,0))
    words=title.split()
    if len(words)>=3: center(1180," ".join(words[:2]),92,(212,175,55)); center(1295," ".join(words[2:]),92,(212,175,55))
    else: center(1230,title,110,(255,80,80))
    center(1430,f"{side} · {price:.2f}",84,(212,175,55)); center(1530,f"Вход был: {entry:.2f}",48,(245,230,190))
    path=Path(__file__).with_name("tp_card.png"); img.save(path); return path

def check_tp(chats):
    if not OPEN: return
    try: df=fetch(); r=df.iloc[-2]
    except Exception as e: logging.warning("TP check data error %s",e); return
    sgn=1 if OPEN["side"]=="BUY" else -1; hit=None
    for name in ("tp1","tp2","tp3"):
        if name not in OPEN["hit"] and ((sgn==1 and r.high>=OPEN[name]) or (sgn==-1 and r.low<=OPEN[name])):
            hit=name; break
    sl_hit=(sgn==1 and r.low<=OPEN["sl"]) or (sgn==-1 and r.high>=OPEN["sl"])
    # If SL and TP are both inside one candle, assume SL first (conservative).
    if sl_hit:
        title,price="СТОП-ЛОСС",OPEN["sl"]; done=True
        JOURNAL.append("BE" if OPEN.get("be") else "SL")
        LOSS["streak"]=0 if OPEN.get("be") else LOSS["streak"]+1
        LOSS["day"]=str(pd.Timestamp.now(tz="Asia/Jerusalem").date())
    elif hit:
        titles={"tp1":"ПЕРВЫЙ ТЕЙК ДОСТИГНУТ","tp2":"ВТОРОЙ ТЕЙК ДОСТИГНУТ","tp3":"ТРЕТИЙ ТЕЙК ДОСТИГНУТ"}
        title,price=titles[hit],OPEN[hit]; OPEN["hit"].append(hit); done=hit=="tp3"
        JOURNAL.append(hit.upper()); LOSS["streak"]=0
        if hit=="tp1" and not OPEN.get("be"):
            OPEN["be"]=True; OPEN["sl"]=OPEN["entry"]; title="ПЕРВЫЙ ТЕЙК · СТОП В БЕЗУБЫТОК"
    else: return
    cap=f"{title} · {OPEN['side']} XAUUSD.s · цена {price:.2f}"
    try: pic=tp_card(title,OPEN["side"],price,OPEN["entry"])
    except Exception: pic=None
    for chat in chats:
        try: photo(chat,pic,cap) if pic else send(chat,cap)
        except Exception: logging.exception("TP notification failed")
    if done: OPEN.clear()

def auto():
    global LAST_SIGNAL,DAY_COUNT,DAY
    last_tp_check=0; last_news=0; last_trend=None; seen_news=set()
    while True:
        try:
            now=pd.Timestamp.now(tz="Asia/Jerusalem")
            if DAY!=now.date(): DAY=now.date(); DAY_COUNT=0; LOSS["streak"]=0
            chats=chats_all()
            if OPEN and time.time()-last_tp_check>=60:
                check_tp(chats); last_tp_check=time.time()
            # Check for a signal every 30 seconds, but use only a completed candle.
            df=fetch(); i=len(df)-2; age=market_age(df,i)
            side,reason=detect_signal(df,i)
            key=f"{df.ts.iloc[i]}_{side}"
            cooldown=LAST_SIGNAL is None or (now-LAST_SIGNAL).total_seconds()>=COOLDOWN_MIN*60
            loss_stop=LOSS["streak"]>=LOSS_LIMIT
            if side and age<=MAX_SIGNAL_AGE_MIN and key not in SENT_KEYS and DAY_COUNT<MAX_DAILY_SIGNALS and cooldown and not loss_stop and not OPEN:
                entry=float(df.close.iloc[i]); sl,tp1,tp2,tp3,risk=levels(df,i,side,entry)
                rr=abs(tp2-entry)/abs(entry-sl)
                if rr>=MIN_RR:
                    SENT_KEYS.add(key); DAY_COUNT+=1; LAST_SIGNAL=now
                    OPEN.update({"side":side,"entry":entry,"sl":sl,"tp1":tp1,"tp2":tp2,"tp3":tp3,"hit":[],"off":0.0})
                    cap=caption(df,i,side,entry,"trend")
                    try: pic=card(df,i,side,entry,"trend")
                    except Exception: pic=None
                    for chat in chats:
                        try: photo(chat,pic,cap) if pic else send(chat,cap)
                        except Exception: logging.exception("signal notification failed")
            if time.time()-last_trend>300:
                current=trend_bias(df.iloc[i])
                if last_trend and current!=last_trend:
                    for chat in chats:
                        try: send(chat,"🔄 СМЕНА ТРЕНДА: "+current+"\n"+trend_text(df))
                        except Exception: pass
                last_trend=current; last_trend=time.time()
            if time.time()-last_news>1800:
                fresh=[t for t in fetch_news(20) if t not in seen_news]
                if seen_news:
                    for t in fresh:
                        for chat in chats:
                            try: send(chat,"📰 "+t)
                            except Exception: pass
                seen_news.update(fresh); last_news=time.time()
        except Exception as e: logging.exception("auto loop error: %s",e)
        time.sleep(SCAN_SECONDS)

def handle(chat,text):
    s=subs()
    if text=="/start":
        s.add(chat); SUBS.write_text(json.dumps(sorted(s))); send(chat,"🔔 Автосигналы GOLD AI PRO 18.0 включены. Сигналы — справочные, не гарантия прибыли.")
    elif text=="/stop":
        s.discard(chat); SUBS.write_text(json.dumps(sorted(s))); send(chat,"Автосигналы выключены.")
    elif text in ("/signal","📊 СИГНАЛ"): check(chat)
    elif text in ("/impulse","🚀 ИМПУЛЬС"): check(chat,impulse=True)
    elif text in ("/price","💰 ЦЕНА"):
        df=fetch(); send(chat,f"💰 Bybit {SYMBOL} ≈ {df.close.iloc[-1]:.2f}\nЭто XAUUSDT perpetual reference; XAUUSD.s CFD может немного отличаться.")
    elif text in ("/status","📡 СТАТУС"):
        df=fetch(); r=df.iloc[-2]; b,s=scores(df,len(df)-2)
        send(chat,f"📡 Тренд H1/M15: {trend_bias(r)}\nADX M5/M15 {r.adx:.0f}/{r.m15_adx:.0f}\nRSI {r.rsi:.0f} · BUY {b}/7 · SELL {s}/7\nВозраст свечи {market_age(df,len(df)-2):.1f} мин")
    elif text in ("/news","📰 НОВОСТИ"): send(chat,news_text())
    elif text in ("/trend","🔄 ТРЕНД"): send(chat,trend_text(fetch()))
    elif text in ("/why","❓ ПОЧЕМУ НЕТ СИГНАЛА"): send(chat,why_text(fetch()))
    elif text in ("/stats","📈 СТАТИСТИКА"):
        from collections import Counter
        c=Counter(JOURNAL)
        send(chat,f"📈 СТАТИСТИКА С ЗАПУСКА\nTP1: {c['TP1']} · TP2: {c['TP2']} · TP3: {c['TP3']}\nСтопов: {c['SL']} · Безубыток: {c['BE']}\nСерия убытков: {LOSS['streak']}\nСигналов сегодня: {DAY_COUNT}/{MAX_DAILY_SIGNALS}")
    else: send(chat,"Команды: /signal /impulse /price /status /news /trend /why /stats /stop")

def health():
    from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
    class H(BaseHTTPRequestHandler):
        def do_GET(self): self.send_response(200); self.end_headers(); self.wfile.write(b"OK")
        def log_message(self,*a): pass
    ThreadingHTTPServer(("0.0.0.0",int(os.environ.get("PORT","10000"))),H).serve_forever()

if __name__=="__main__":
    if not TOKEN: raise SystemExit("Set BOT_TOKEN in Render Environment.")
    threading.Thread(target=health,daemon=True).start()
    threading.Thread(target=auto,daemon=True).start()
    print("GOLD AI PRO 18.0 started; source Bybit public XAUUSDT reference.")
    off=None
    while True:
        try:
            r=SESSION.get(f"{API}/getUpdates",params={"timeout":30,"offset":off},timeout=40)
            r.raise_for_status()
            for u in r.json().get("result",[]):
                off=u["update_id"]+1; m=u.get("message") or {}
                if m.get("chat") and m.get("text"):
                    try: handle(m["chat"]["id"],m["text"].strip())
                    except Exception: logging.exception("Telegram command error")
        except Exception as e: logging.warning("polling error: %s",e); time.sleep(5)
