#!/usr/bin/env python3
# Telegram-бот для передачи золотых сигналов (компактный, в одном файле)
# pip install pandas numpy requests pillow
# 1) Вставьте свой токен ниже 2) python3 telegram_gold_bot_lite.py
импорт json, os, threading, time
from pathlib import Path
import numpy as np, pandas as pd, requests

TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "") или "ВСТАВЬ_СВОЙ_ТОКЕН_СЮДА"
API = f"https://api.telegram.org/bot{TOKEN}"
ЛОТ = 0.10
SUBS = Path(__file__).with_name("subs.json")
KEYS = {"keyboard": [[{"text": "📊 СИГНАЛ"}, {"text": "🚀 ИМПУЛЬС"}],
                     [{"text": "💰 ЦЕНА"}, {"text": "📡 СТАТУС"}]],
        "resize_keyboard": True}
ОТКЛЮЧЕНИЕ = [("2026-12-23 15:30", "2026-12-23 16:30"),
            ("2026-12-24 15:30", "2026-12-24 16:15")]

# ---------- рыночные данные ----------
def fetch():
    url = "https://query1.finance.yahoo.com/v8/finance/chart/GC%3DF?interval=5m&range=10d"
    r = requests.get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=30).json()
    res = r["chart"]["result"][0]; q = res["indicators"]["quote"][0]
    df = pd.DataFrame({"ts": pd.to_datetime(res["timestamp"], unit="s", utc=True),
                       "открыто": q["открыто"], "высокий": q["высокий"], "низкий": q["низкий"],
                       "close": q["close"], "volume": q["volume"]}).dropna().reset_index(drop=True)
    ema = lambda s, n: s.ewm(span=n, adjust=False).mean()
    df["ema20"] = ema(df.close, 20)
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
    плюс = pd.Series(np.where((upm>dnm)&(upm>0), upm, 0.0), index=m.index)
    минус = pd.Series(np.where((dnm>upm)&(dnm>0), dnm, 0.0), index=m.index)
    trm = pd.concat([m.high-m.low, (m.high-m.close.shift()).abs(),
                     (m.low-m.close.shift()).abs()], axis=1).max(axis=1)
    а = trm.ewm(альфа=1/14, корректировка=False).mean()
    pdi = 100*plus.ewm(альфа=1/14, корректировка=False).mean()/a
    mdi = 100*минус.ewm(альфа=1/14, корректировка=False).mean()/a
    m["adx"] = (100*(pdi-mdi).abs()/(pdi+mdi).replace(0, np.nan)).ewm(alpha=1/14, adjust=False).mean()
    m["from"] = m.ts + pd.Timedelta(minutes=15)
    df = pd.merge_asof(df, m[["from","close","ema50","slope","adx"]].rename(
        columns={"close":"m15"}), left_on="ts", right_on="from", direction="backward")
    df["local"] = df.ts.dt.tz_convert("Asia/Jerusalem")
    мин = df.local.dt.hour*60 + df.local.dt.minute
    df["session"] = np.where((mins>=600)&(mins<780), "London",
                    np.where((mins>=960)&(mins<1140), "New York", ""))
    для a_, b_ в режиме BLACKOUT:
        df.loc[(df.local.dt.tz_localize(None) >= a_) &
               (df.local.dt.tz_localize(None) < b_), "session"] = ""
    df["range_hi"] = df.high.shift(1).rolling(12).max()
    df["range_lo"] = df.low.shift(1).rolling(12).min()
    df["vol_avg"] = df.volume.shift(1).rolling(20).mean()
    return df

def offset(df): # GC=F минус спотовая цена, чтобы показать цены Bybit
    попробуйте:
        spot = float(requests.get("https://api.gold-api.com/price/XAU", timeout=10).json()["price"])
        off = float(df.close.iloc[-1]) - spot
        если -10 <= off <= 50:
            Path("offset.json").write_text(json.dumps({"off": off})); return off
    кроме исключения:
        пароль
    попробуйте:
        return float(json.loads(Path("offset.json").read_text())["off"])
    кроме исключения:
        return 20.0

# ---------- стратегия ----------
def trend_signal(df, i):
    r, p = df.iloc[i], df.iloc[i-1]
    if not r.session or pd.isna(r.ema50) or r.adx < 30: return None
    body, rng = abs(r.close-r.open), max(r.high-r.low, 1e-9)
    покупка = (r.m15 > r.ema50 + r.atr и r.slope > 0 и p.low <= p.ema20 + .15*p.atr
           и r.close > r.ema20 и r.close > p.high и 45 <= r.rsi <= 65
           и r.rsi > p.rsi и r.close > r.open и body >= .5*rng)
    sell = (r.m15 < r.ema50 - r.atr and r.slope < 0 and p.high >= p.ema20 - .15*p.atr
            и r.close < r.ema20 и r.close < p.low и 35 <= r.rsi <= 55
            и r.rsi < p.rsi и r.close < r.open и body >= .5*rng)
    Возвращать "BUY", если покупка, иначе "SELL", если продажа, иначе None

def impulse_signal(df, i):
    r = df.iloc[i]
    if not r.session or pd.isna(r.range_hi) or not r.vol_avg or r.adx < 20: return None
    if r.volume < 1.8 * r.vol_avg: return None
    body, rng = abs(r.close-r.open), max(r.high-r.low, 1e-9)
    покупка = (r.m15 > r.ema50 и r.slope > 0 и r.close > r.range_hi
           и r.close > r.open и body >= .6*rng и 55 < r.rsi < 75)
    sell = (r.m15 < r.ema50 and r.slope < 0 and r.close < r.range_lo
            и r.close < r.open и body >= .6*rng и 25 < r.rsi < 45)
    Возвращать "BUY", если покупка, иначе "SELL", если продажа, иначе None

def pick(df, i):
    t, im = trend_signal(df, i), impulse_signal(df, i)
    Если t и im, и t != im: вернуть None, None
    return (t, "trend") if t else (im, "impulse") if im else (None, None)

def scores(df, i):
    r = df.iloc[i]
    b = sum([r.m15 > r.ema50, r.slope > 0, r.close > r.ema20, r.rsi > 50, r.close > r.open])
    s = sum([r.m15 < r.ema50, r.slope < 0, r.close < r.ema20, r.rsi < 50, r.close < r.open])
    return int(b), int(s)

def levels(df, i, side, entry, strategy):
    r, p = df.iloc[i], df.iloc[i-1]; s = 1, если side == "BUY", иначе -1
    if strategy == "impulse": risk = r.atr
    иначе:
        swing = min(p.low, r.low) if s == 1 else max(p.high, r.high)
        risk = min(max(abs(entry-swing), .8*r.atr), 1.6*r.atr)
    возвращаемая точка входа - s*риск, точка входа + s*2*риск, риск

# ---------- картинка карты ----------
def card(df, i, side, entry, strategy):
    from PIL import Image, ImageDraw, ImageFont
    r = df.iloc[i]; sl, tp, risk = levels(df, i, side, entry, strategy)
    off, s = offset(df), 1 if side == "BUY" else -1
    W, H = 1000, 1400
    img = Image.new("RGB", (W, H), (5, 5, 8)); d = ImageDraw.Draw(img)
    золотой, кремовый = (212, 175, 55), (245, 230, 190)
    accent = (46, 204, 113) if side == "BUY" else (255, 64, 64)
    for inset, wdt in [(24, 6), (48, 2), (70, 1)]:
        d.rectangle([inset, inset, W-inset, H-inset], outline=gold, width=wdt)
    def font(size, bold=True):
        names = ["/usr/share/fonts/truetype/dejavu/DejaVuSerif-Bold.ttf",
                 "C:/Windows/Fonts/georgiab.ttf", "/System/Library/Fonts/Supplemental/Georgia Bold.ttf"]
        for n in names:
            try: return ImageFont.truetype(n, size)
            except Exception: pass
        return ImageFont.load_default()
    def center(y, text, size, fill):
        d.text((W/2, y), text, font=font(size), fill=fill, anchor="mm")
    b, sell = scores(df, i)
    cx = W//2
    d.polygon([(cx-90,190),(cx-90,110),(cx-45,155),(cx,95),(cx+45,155),(cx+90,110),(cx+90,190)], fill=gold)
    d.rectangle([cx-90,190,cx+90,208], fill=gold)
    центр(270, "WALLY — XAUUSD", 58, золото)
    центр(370, ("ИМПУЛЬС · " если стратегия == "импульс" иначе "") + сторона, 84, акцент)
    центр(450, f"КУПИТЬ {b}/5 · ПРОДАТЬ {sell}/5 · {r.local:%H:%M}", 36, крем)
    d.line([140, 520, W-140, 520], fill=gold, width=3)
    строки = [(f"Вход: {entry-off:.2f}", cream), (f"SL: {sl-off:.2f}", (255,110,110)),
            (f"TP1: {entry-off+s*risk:.2f}", (120,255,170)),
            (f"TP2: {tp-off:.2f}", (120,255,170)),
            (f"TP3: {entry-off+s*3*risk:.2f}", (120,255,170))]
    y = 640
    для текста, столбец в строках:
        центр (у, текст, 66, столбец); у += 105
    center(y+20, f"Лот {LOT:.2f} · риск при SL: {risk*LOT*100:.0f}", 40, кремовый)
    если стратегия == "импульс":
        center(y+90, "ранний вход — размер в 2 раза меньше", 34, gold)
    center(H-90, "цены под Bybit · первое демо", 32, (150,150,150))
    path = Path(__file__).with_name("signal_card.png"); img.save(path); return path

def caption(df, i, side, entry, strategy):
    off = offset(df); sl, tp, risk = levels(df, i, side, entry, strategy)
    lab = "⚡ ИМПУЛЬС " if Strategy == "импульс" else ""
    return (f"{'🟢' if side=='BUY' else '🔴'} {lab}{side} XAUUSD.s\n"
            f"Вход: {entry-off:.2f} · SL: {sl-off:.2f} · TP2: {tp-off:.2f}")

# ---------- телеграмма ----------
def tg(method, **kw):
    return requests.post(f"{API}/{method}", json=kw, timeout=35).json()
def send(chat, text): tg("sendMessage", chat_id=chat, text=text, reply_markup=KEYS)
def photo(chat, path, cap):
    with open(path, "rb") as f:
        requests.post(f"{API}/sendPhoto", data={"chat_id": chat, "caption": cap},
                      files={"photo": f}, timeout=60)
def subs(): return set(json.loads(SUBS.read_text())) if SUBS.exists() else set()

def check(chat, only=None):
    df, i = fetch(), None
    i = len(df) - 2
    if only == "trend": side, strat = trend_signal(df, i), "trend"
    elif only == "impulse": side, strat = impulse_signal(df, i), "impulse"
    иначе: сторона, страт = pick(df, i)
    Если не сбоку:
        b, s = scores(df, i)
        send(chat, f"Сейчас чистого сигнала нет.\nBUY {b}/5 · SELL {s}/5"); возвращаться
    entry = float(df.close.iloc[i])
    try: photo(chat, card(df, i, side, entry, strat), caption(df, i, side, entry, strat))
    except Exception: send(chat, caption(df, i, side, entry, strat))

def auto():
    sent = set()
    while True:
        попробуйте:
            now = pd.Timestamp.now(tz="Asia/Jerusalem"); mins = now.hour*60+now.minute
            Если now.weekday() < 5 и now.minute % 5 == 1, и (600 <= mins <= 790 или 960 <= mins <= 1150):
                df = fetch(); i = len(df)-2
                возраст = (pd.Timestamp.now(tz="UTC") - df.ts.iloc[i]).seconds/60
                side, strat = pick(df, i); key = f"{df.ts.iloc[i]}_{side}_{strat}"
                если сторона и возраст <= 20 и ключ отсутствует в отправленном сообщении:
                    sent.add(key); entry = float(df.close.iloc[i])
                    cap = caption(df, i, side, entry, strat)
                    try: pic = card(df, i, side, entry, strat)
                    за исключением исключения: pic = None
                    for chat in subs():
                        photo(chat, pic, cap) if pic else send(chat, cap)
        except Exception as e: print("auto error:", e)
        time.sleep(30)

def handle(chat, text):
    s = subs()
    если текст == "/start":
        s.add(chat); SUBS.write_text(json.dumps(sorted(s)))
        send(chat, "🔔 Автосигналы по золоту включены.\nПн–пт 10:00–13:00 и 16:00–19:00.")
    elif text == "/stop":
        s.discard(chat); SUBS.write_text(json.dumps(sorted(s))); send(chat, "Выключено.")
    текст elif ("/signal", "📊 СИГНАЛ"): check(chat, "trend")
    текст elif в ("/impulse", "🚀 ИМПУЛЬС"): check(chat, "impulse")
    текст elif в ("/price", "💰 ЦЕНА"):
        df = fetch(); send(chat, f"💰 Bybit XAUUSD.s ≈ {df.close.iloc[-1]-offset(df):.2f}")
    текст elif в ("/status", "📡 СТАТУС"):
        df = fetch(); r = df.iloc[-1]; b, sell = scores(df, len(df)-1)
        send(chat, f"📡 Тренд M15: {'вверх' if r.m15>r.ema50 else 'вниз'} (ADX {r.adx:.0f})\n"
                   f"RSI {r.rsi:.0f} · ПОКУПКА {b}/5 · ПРОДАЖА {sell}/5\n"
                   f"Сессия: {r.session или 'внеторговые часы'}")
    else: send(chat, "Команды: /signal /impulse /price /status /stop")

если __name__ == "__main__":
    if "ВСТАВЬ" в TOKEN: поднять SystemExit("Вставить свой токен в TOKEN в начале файла.")
    threading.Thread(target=auto, daemon=True).start()
    print("Бот запущен"); off = None
    while True:
        попробуйте:
            r = requests.get(f"{API}/getUpdates", params={"timeout": 30, "offset": off}, timeout=40)
            for u in r.json().get("result", []):
                off = u["update_id"] + 1; m = u.get("message") or {}
                if m.get("chat") and m.get("text"): handle(m["chat"]["id"], m["text"].strip())
        за исключением исключения как e:
            print("Ошибка опроса:", e); time.sleep(5)
