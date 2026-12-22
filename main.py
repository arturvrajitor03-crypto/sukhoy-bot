#!/usr/bin/env python3
# GOLD AI PRO 19.0 — Telegram gold reference bot
# Python 3.11 | requirements: requests, pandas, numpy, Pillow
# IMPORTANT:
# Bybit XAUUSDT is a reference market, NOT the exact Bybit TradFi XAUUSD.s CFD.
# If Bybit API returns 403, the bot reports WAIT / data unavailable. It never invents prices.
# Signals are educational/advisory only; they are not guaranteed profitable.

import os
import time
import json
import logging
import threading
import xml.etree.ElementTree as ET
from pathlib import Path
from datetime import datetime
from zoneinfo import ZoneInfo

import requests
import pandas as pd
import numpy as np
from PIL import Image, ImageDraw, ImageFont

# ---------------- CONFIG ----------------
TOKEN = (os.getenv("BOT_TOKEN") or os.getenv("TELEGRAM_BOT_TOKEN")
         or os.getenv("TELEGRAM_TOKEN") or "").strip()
SYMBOL = os.getenv("BYBIT_SYMBOL", "XAUUSDT").upper()
CATEGORY = os.getenv("BYBIT_CATEGORY", "linear")
SCAN_SECONDS = max(30, int(os.getenv("SCAN_SECONDS", "60")))
COOLDOWN_MIN = max(15, int(os.getenv("COOLDOWN_MIN", "45")))
MAX_DAILY_SIGNALS = max(1, int(os.getenv("MAX_DAILY_SIGNALS", "5")))
MIN_ADX = float(os.getenv("MIN_ADX", "18"))
MAX_SIGNAL_AGE_MIN = 12
TZ = ZoneInfo("Asia/Jerusalem")
BASES = ["https://api.bybit.com", "https://api.bytick.com"]
API = f"https://api.telegram.org/bot{TOKEN}"
ROOT = Path(__file__).resolve().parent
ASSETS = ROOT / "assets"
SUBS_FILE = ROOT / "subs.json"
LOG_FILE = ROOT / "bot.log"

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
S = requests.Session()
S.headers.update({"User-Agent": "GOLD-AI-PRO-19/1.0", "Accept": "application/json"})
LOCK = threading.Lock()
SUBSCRIBERS = set()
LAST_SIGNAL_KEY = None
LAST_SIGNAL_TIME = 0
SIGNALS_TODAY = 0
TODAY = datetime.now(TZ).date()
OPEN_TRADE = None
JOURNAL = {"TP1": 0, "TP2": 0, "TP3": 0, "SL": 0, "BE": 0}
LAST_ERROR = "Ещё не запрашивали рынок."
LAST_PRICE = None
LAST_PRICE_TIME = None

KEYBOARD = {
    "keyboard": [
        [{"text": "📊 СИГНАЛ"}, {"text": "🚀 ИМПУЛЬС"}],
        [{"text": "💰 ЦЕНА"}, {"text": "📡 СТАТУС"}],
        [{"text": "📰 НОВОСТИ"}, {"text": "🔄 ТРЕНД"}],
        [{"text": "❓ ПОЧЕМУ НЕТ СИГНАЛА"}, {"text": "📈 СТАТИСТИКА"}],
    ],
    "resize_keyboard": True
}

# ---------------- TELEGRAM ----------------
def tg(method, **kwargs):
    r = S.post(f"{API}/{method}", json=kwargs, timeout=40)
    r.raise_for_status()
    data = r.json()
    if not data.get("ok"):
        raise RuntimeError(data.get("description", "Telegram API error"))
    return data["result"]

def send(chat, text):
    tg("sendMessage", chat_id=chat, text=text, reply_markup=KEYBOARD)

def send_photo(chat, path, caption):
    with open(path, "rb") as f:
        r = S.post(f"{API}/sendPhoto", data={"chat_id": chat, "caption": caption},
                   files={"photo": f}, timeout=60)
    r.raise_for_status()
    if not r.json().get("ok"):
        raise RuntimeError(r.json().get("description", "sendPhoto failed"))

def load_subs():
    global SUBSCRIBERS
    try:
        SUBSCRIBERS = set(int(x) for x in json.loads(SUBS_FILE.read_text()))
    except Exception:
        SUBSCRIBERS = set()

def save_subs():
    SUBS_FILE.write_text(json.dumps(sorted(SUBSCRIBERS)))

def broadcast(text, photo_path=None, caption=None):
    with LOCK:
        chats = list(SUBSCRIBERS)
    for chat in chats:
        try:
            if photo_path and Path(photo_path).exists():
                send_photo(chat, photo_path, caption or text)
            else:
                send(chat, text)
        except Exception:
            logging.exception("Broadcast failed for chat %s", chat)

# ---------------- BYBIT DATA ----------------
def bybit_get(path, params):
    errors = []
    for base in BASES:
        try:
            r = S.get(base + path, params=params, timeout=15)
            if r.status_code in (403, 451):
                errors.append(f"{base} HTTP {r.status_code} (доступ заблокирован)")
                continue
            r.raise_for_status()
            j = r.json()
            if j.get("retCode") != 0:
                errors.append(f"{base}: {j.get('retMsg', 'API error')}")
                continue
            return j["result"]
        except Exception as e:
            errors.append(f"{base}: {str(e)[:160]}")
    raise RuntimeError("Bybit недоступен: " + " | ".join(errors))

def fetch_raw(interval="5", limit=1000):
    result = bybit_get("/v5/market/kline", {
        "category": CATEGORY, "symbol": SYMBOL, "interval": interval, "limit": limit
    })
    rows = result.get("list", [])
    if not rows:
        raise RuntimeError("Bybit вернул пустые свечи.")
    df = pd.DataFrame(rows, columns=["start","open","high","low","close","volume","turnover"])
    for c in ["open","high","low","close","volume"]:
        df[c] = pd.to_numeric(df[c], errors="coerce")
    df["ts"] = pd.to_datetime(pd.to_numeric(df["start"]), unit="ms", utc=True)
    return df[["ts","open","high","low","close","volume"]].dropna().sort_values("ts").drop_duplicates("ts").reset_index(drop=True)

def ema(s, n):
    return s.ewm(span=n, adjust=False).mean()

def indicators(df):
    x = df.copy()
    x["ema20"] = ema(x.close, 20)
    x["ema50"] = ema(x.close, 50)
    x["ema200"] = ema(x.close, 200)
    x["slope20"] = x.ema20 - x.ema20.shift(4)
    delta = x.close.diff()
    gain = delta.clip(lower=0).ewm(alpha=1/14, adjust=False).mean()
    loss = (-delta.clip(upper=0)).ewm(alpha=1/14, adjust=False).mean()
    x["rsi"] = 100 - 100/(1 + gain/loss.replace(0, np.nan))
    prev = x.close.shift()
    tr = pd.concat([x.high-x.low, (x.high-prev).abs(), (x.low-prev).abs()], axis=1).max(axis=1)
    x["atr"] = tr.ewm(alpha=1/14, adjust=False).mean()
    up, down = x.high.diff(), -x.low.diff()
    plus = pd.Series(np.where((up > down) & (up > 0), up, 0.0), index=x.index)
    minus = pd.Series(np.where((down > up) & (down > 0), down, 0.0), index=x.index)
    pdi = 100*plus.ewm(alpha=1/14, adjust=False).mean()/x.atr.replace(0, np.nan)
    mdi = 100*minus.ewm(alpha=1/14, adjust=False).mean()/x.atr.replace(0, np.nan)
    dx = 100*(pdi-mdi).abs()/(pdi+mdi).replace(0, np.nan)
    x["adx"] = dx.ewm(alpha=1/14, adjust=False).mean()
    x["range_hi"] = x.high.shift(1).rolling(20).max()
    x["range_lo"] = x.low.shift(1).rolling(20).min()
    x["vol_avg"] = x.volume.shift(1).rolling(20).mean()
    x["closed_at"] = x.ts + pd.Timedelta(minutes=5)
    x["local"] = x.ts.dt.tz_convert("Asia/Jerusalem")
    return x

def fetch_market():
    m5 = indicators(fetch_raw("5", 1000))
    m15 = indicators(fetch_raw("15", 300))
    h1 = indicators(fetch_raw("60", 300))
    cols = ["ts","close","ema50","ema200","slope20","rsi","adx","atr"]
    m15 = m15[cols].copy()
    h1 = h1[cols].copy()
    m15["available_at"] = m15.ts + pd.Timedelta(minutes=15)
    h1["available_at"] = h1.ts + pd.Timedelta(minutes=60)
    m15 = m15.drop(columns="ts").add_prefix("m15_").rename(columns={"m15_available_at":"m15_available_at"})
    h1 = h1.drop(columns="ts").add_prefix("h1_").rename(columns={"h1_available_at":"h1_available_at"})
    x = pd.merge_asof(m5.sort_values("ts"), m15.sort_values("m15_available_at"),
                      left_on="ts", right_on="m15_available_at", direction="backward")
    x = pd.merge_asof(x.sort_values("ts"), h1.sort_values("h1_available_at"),
                      left_on="ts", right_on="h1_available_at", direction="backward")
    return x

def age_minutes(df, i):
    return (pd.Timestamp.now(tz="UTC") - df.closed_at.iloc[i]).total_seconds()/60

def bias(r):
    bull = r.h1_close > r.h1_ema50 > r.h1_ema200 and r.m15_close > r.m15_ema50
    bear = r.h1_close < r.h1_ema50 < r.h1_ema200 and r.m15_close < r.m15_ema50
    return "BUY" if bull else "SELL" if bear else "NEUTRAL"

def scores(r):
    buy = sum([r.h1_close > r.h1_ema50, r.h1_ema50 > r.h1_ema200,
               r.m15_close > r.m15_ema50, r.close > r.ema20,
               r.slope20 > 0, r.rsi > 50, r.close > r.open])
    sell = sum([r.h1_close < r.h1_ema50, r.h1_ema50 < r.h1_ema200,
                r.m15_close < r.m15_ema50, r.close < r.ema20,
                r.slope20 < 0, r.rsi < 50, r.close < r.open])
    return int(buy), int(sell)

def detect(df, i, impulse=False):
    r, p = df.iloc[i], df.iloc[i-1]
    if age_minutes(df, i) > MAX_SIGNAL_AGE_MIN:
        return None, "устаревшая свеча"
    if pd.isna(r.h1_ema200) or pd.isna(r.m15_ema200) or pd.isna(r.atr) or r.atr <= 0:
        return None, "недостаточно истории"
    if r.adx < MIN_ADX or r.m15_adx < MIN_ADX:
        return None, "слабый тренд / флэт"
    direction = bias(r)
    body = abs(r.close-r.open)
    candle_range = max(r.high-r.low, 1e-9)
    stretch = abs(r.close-r.ema20)/r.atr
    if stretch > 1.5:
        return None, "цена слишком далеко от EMA20"
    buy_pull = p.low <= p.ema20 + .25*p.atr and p.close >= p.ema50-.25*p.atr
    sell_pull = p.high >= p.ema20 - .25*p.atr and p.close <= p.ema50+.25*p.atr
    buy_confirm = r.close > p.high and r.close > r.open and body >= .42*candle_range and 51 <= r.rsi <= 68
    sell_confirm = r.close < p.low and r.close < r.open and body >= .42*candle_range and 32 <= r.rsi <= 49
    buy = direction == "BUY" and buy_pull and buy_confirm
    sell = direction == "SELL" and sell_pull and sell_confirm
    if impulse:
        buy = direction == "BUY" and r.close > r.range_hi and r.close > r.open and body >= .60*candle_range and r.rsi < 74 and r.volume >= 1.5*r.vol_avg and stretch <= 1.65
        sell = direction == "SELL" and r.close < r.range_lo and r.close < r.open and body >= .60*candle_range and r.rsi > 26 and r.volume >= 1.5*r.vol_avg and stretch <= 1.65
    if buy: return "BUY", "подтверждённый сетап"
    if sell: return "SELL", "подтверждённый сетап"
    return None, "нет подтверждённой комбинации условий"

def trade_levels(r, p, side, entry):
    sign = 1 if side == "BUY" else -1
    atr = float(r.atr)
    swing = min(float(p.low), float(r.low)) - .12*atr if sign == 1 else max(float(p.high), float(r.high)) + .12*atr
    risk = min(max(abs(entry-swing), 1.05*atr), 2.1*atr)
    sl = entry-sign*risk
    return sl, entry+sign*risk, entry+sign*2*risk, entry+sign*3*risk

# ---------------- SIGNAL CARD ----------------
def make_card(df, i, side, entry, impulse=False):
    # Optional user images: put BUY.jpg and SELL.jpg inside assets/.
    # If no image is uploaded yet, the bot makes a simple card itself.
    r, p = df.iloc[i], df.iloc[i-1]
    sl, tp1, tp2, tp3 = trade_levels(r, p, side, entry)
    img_path = ASSETS / ("BUY.jpg" if side == "BUY" else "SELL.jpg")
    W, H = 1000, 1450
    if img_path.exists():
        base = Image.open(img_path).convert("RGB")
        base.thumbnail((W, 850))
        img = Image.new("RGB", (W,H), (5,5,8))
        img.paste(base, ((W-base.width)//2, 0))
    else:
        img = Image.new("RGB", (W,H), (5,5,8))
    d = ImageDraw.Draw(img)
    try:
        fbig = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", 62)
        fmid = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", 48)
        fsmall = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", 28)
    except Exception:
        fbig = fmid = fsmall = ImageFont.load_default()
    gold=(220,180,50); green=(80,240,140); red=(255,80,80); white=(245,245,245)
    d.text((W//2, 890), ("⚡ ИМПУЛЬС " if impulse else "")+side+" XAUUSD", fill=green if side=="BUY" else red, font=fbig, anchor="mm")
    d.text((W//2, 990), f"ВХОД {entry:.2f}", fill=gold, font=fmid, anchor="mm")
    d.text((W//2, 1080), f"SL  {sl:.2f}", fill=red, font=fmid, anchor="mm")
    d.text((W//2, 1170), f"TP1 {tp1:.2f}", fill=green, font=fmid, anchor="mm")
    d.text((W//2, 1260), f"TP2 {tp2:.2f}", fill=green, font=fmid, anchor="mm")
    d.text((W//2, 1350), f"TP3 {tp3:.2f}", fill=green, font=fmid, anchor="mm")
    out = ROOT / "signal_card.jpg"
    img.save(out, quality=92)
    return out

def signal_caption(df, i, side, entry, impulse=False):
    r,p=df.iloc[i],df.iloc[i-1]
    sl,tp1,tp2,tp3=trade_levels(r,p,side,entry)
    return (f"{'⚡ ИМПУЛЬС ' if impulse else ''}{'🟢 BUY' if side=='BUY' else '🔴 SELL'} XAUUSD.s\\n"
            f"Источник: Bybit {SYMBOL} (референс, не точная CFD-котировка)\\n"
            f"Вход: {entry:.2f} · SL: {sl:.2f}\\nTP1: {tp1:.2f} · TP2: {tp2:.2f} · TP3: {tp3:.2f}\\n"
            "⚠️ Сигнал не гарантирует прибыль. Проверь котировку и риск перед сделкой.")

def do_signal(chat, impulse=False):
    try:
        df=fetch_market(); i=len(df)-2
        side,reason=detect(df,i,impulse)
        if not side:
            b,s=scores(df.iloc[i])
            send(chat,f"🟡 WAIT — сигнала нет\\nBUY {b}/7 · SELL {s}/7\\nПричина: {reason}")
            return
        entry=float(df.close.iloc[i])
        cap=signal_caption(df,i,side,entry,impulse)
        try:
            pic=make_card(df,i,side,entry,impulse)
            send_photo(chat,pic,cap)
        except Exception:
            send(chat,cap)
    except Exception as e:
        send(chat,"❌ Данные рынка недоступны. Сигнал не выдаю.\\n"+str(e)[:700])

def price_text():
    result=bybit_get("/v5/market/tickers",{"category":CATEGORY,"symbol":SYMBOL})
    row=result.get("list",[])
    if not row: raise RuntimeError("Нет тикера.")
    return f"💰 Bybit {SYMBOL}: {row[0].get('lastPrice','—')}\\nЭто reference-котировка, XAUUSD.s CFD может отличаться."

def status_text():
    df=fetch_market(); i=len(df)-2; r=df.iloc[i]; b,s=scores(r)
    return (f"📡 GOLD AI PRO 19.0\\nИсточник: Bybit {SYMBOL} reference\\nТренд H1/M15: {bias(r)}\\n"
            f"ADX M5/M15: {r.adx:.0f}/{r.m15_adx:.0f} · RSI: {r.rsi:.0f}\\nBUY {b}/7 · SELL {s}/7\\n"
            f"Свеча: {age_minutes(df,i):.1f} мин назад\\nАвтосканирование: каждые {SCAN_SECONDS} сек")

def trend_text():
    df=fetch_market(); r=df.iloc[-2]
    strength="сильный" if r.adx>=25 else "средний" if r.adx>=MIN_ADX else "слабый / флэт"
    return f"🔄 ТРЕНД: {bias(r)} · {strength}\\nЦена {r.close:.2f} · EMA20 {r.ema20:.2f} · EMA50 M15 {r.m15_ema50:.2f}\\nADX {r.adx:.0f}/{r.m15_adx:.0f} · RSI {r.rsi:.0f}"

def why_text():
    df=fetch_market(); i=len(df)-2; r=df.iloc[i]
    side,reason=detect(df,i); b,s=scores(r)
    return f"❓ ПОЧЕМУ НЕТ СИГНАЛА\\nЦена {r.close:.2f} · свеча {age_minutes(df,i):.1f} мин\\nТренд {bias(r)} · ADX {r.adx:.0f}/{r.m15_adx:.0f}\\nRSI {r.rsi:.0f} · BUY {b}/7 · SELL {s}/7\\nПричина: {reason}"

def news_text():
    feeds=["https://www.forexlive.com/feed/news","https://feeds.marketwatch.com/marketwatch/topstories/"]
    words=("gold","fed","cpi","inflation","jobs","payroll","interest rate","powell","dollar","fomc","gdp","pce")
    found=[]
    for url in feeds:
        try:
            root=ET.fromstring(S.get(url,timeout=12).content)
            for it in root.iter("item"):
                title=(it.findtext("title") or "").strip()
                if title and any(w in title.lower() for w in words):
                    found.append(title)
        except Exception:
            pass
    found=list(dict.fromkeys(found))[:8]
    return "📰 НОВОСТИ ПО ЗОЛОТУ\\n"+("\\n".join("• "+x for x in found) if found else "Новости сейчас получить не удалось.")

# ---------------- HANDLERS / AUTO SCAN ----------------
def handle(chat, text):
    global SUBSCRIBERS
    if text in ("/start","/help"):
        SUBSCRIBERS.add(chat); save_subs()
        send(chat,"🥇 GOLD AI PRO 19.0 запущен. Автосигналы включены.\\nИсточник — Bybit XAUUSDT reference, CFD XAUUSD.s может отличаться.\\nНажми кнопку СИГНАЛ.")
    elif text=="/stop":
        SUBSCRIBERS.discard(chat); save_subs(); send(chat,"Автосигналы выключены. Кнопки доступны.")
    elif text in ("/signal","📊 СИГНАЛ"): do_signal(chat)
    elif text in ("/impulse","🚀 ИМПУЛЬС"): do_signal(chat,True)
    elif text in ("/price","💰 ЦЕНА"):
        try: send(chat,price_text())
        except Exception as e: send(chat,"❌ Цена недоступна.\\n"+str(e)[:700])
    elif text in ("/status","📡 СТАТУС"):
        try: send(chat,status_text())
        except Exception as e: send(chat,"❌ Статус недоступен: "+str(e)[:700])
    elif text in ("/news","📰 НОВОСТИ"): send(chat,news_text())
    elif text in ("/trend","🔄 ТРЕНД"):
        try: send(chat,trend_text())
        except Exception as e: send(chat,"❌ Тренд недоступен: "+str(e)[:700])
    elif text in ("/why","❓ ПОЧЕМУ НЕТ СИГНАЛА"):
        try: send(chat,why_text())
        except Exception as e: send(chat,"❌ Анализ недоступен: "+str(e)[:700])
    elif text in ("/stats","📈 СТАТИСТИКА"):
        send(chat,"📈 СТАТИСТИКА\\nВ этой версии журнал сделок ведётся только в памяти процесса.\\nАвтосигналов сегодня: "+str(SIGNALS_TODAY))
    else:
        send(chat,"Кнопки: СИГНАЛ / ИМПУЛЬС / ЦЕНА / СТАТУС / НОВОСТИ / ТРЕНД / ПОЧЕМУ НЕТ СИГНАЛА / СТАТИСТИКА")

def auto_loop():
    global LAST_SIGNAL_KEY,LAST_SIGNAL_TIME,SIGNALS_TODAY,TODAY,LAST_ERROR,LAST_PRICE,LAST_PRICE_TIME
    while True:
        try:
            now=datetime.now(TZ)
            if now.date()!=TODAY:
                TODAY=now.date(); SIGNALS_TODAY=0
            df=fetch_market(); i=len(df)-2
            r=df.iloc[i]; LAST_PRICE=float(r.close); LAST_PRICE_TIME=now
            side,reason=detect(df,i)
            key=f"{r.ts}_{side}"
            if side and key!=LAST_SIGNAL_KEY and SIGNALS_TODAY<MAX_DAILY_SIGNALS and (time.time()-LAST_SIGNAL_TIME)>=COOLDOWN_MIN*60:
                entry=float(r.close); cap=signal_caption(df,i,side,entry)
                try: pic=make_card(df,i,side,entry); broadcast(cap,pic,cap)
                except Exception: broadcast(cap)
                LAST_SIGNAL_KEY=key; LAST_SIGNAL_TIME=time.time(); SIGNALS_TODAY+=1
            LAST_ERROR="OK — рынок проверен, новых условий может не быть."
        except Exception as e:
            LAST_ERROR=str(e)
            logging.exception("Automatic market scan failed")
        time.sleep(SCAN_SECONDS)

def health_server():
    from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200); self.end_headers()
            self.wfile.write(b"GOLD AI PRO 19.0 is alive")
        def log_message(self,*args): pass
    ThreadingHTTPServer(("0.0.0.0",int(os.getenv("PORT","10000"))),H).serve_forever()

def main():
    if not TOKEN:
        raise SystemExit("Render Environment: добавь BOT_TOKEN = токен Telegram-бота")
    load_subs()
    threading.Thread(target=health_server,daemon=True).start()
    threading.Thread(target=auto_loop,daemon=True).start()
    logging.info("GOLD AI PRO 19.0 started; Bybit %s reference",SYMBOL)
    offset=None
    while True:
        try:
            data=S.get(f"{API}/getUpdates",params={"timeout":25,"offset":offset},timeout=35).json()
            if not data.get("ok"):
                logging.warning("Telegram getUpdates: %s",data.get("description"))
                time.sleep(4); continue
            for update in data.get("result",[]):
                offset=update["update_id"]+1
                msg=update.get("message") or update.get("edited_message") or {}
                if msg.get("chat") and msg.get("text"):
                    try: handle(int(msg["chat"]["id"]),msg["text"].strip())
                    except Exception: logging.exception("Telegram command failed")
        except Exception:
            logging.exception("Telegram polling error")
            time.sleep(5)

if __name__=="__main__":
    main()
