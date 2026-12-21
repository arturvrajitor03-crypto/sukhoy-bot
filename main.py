#!/usr/bin/env python3
# Telegram-бот для передачи золотых сигналов (компактный, в одном файле)
# pip install pandas numpy requests pillow
# 1) Вставьте свой токен ниже 2) python3 telegram_gold_bot_lite.py
импорт json, os, threading, time
from pathlib import Path
import numpy as np, pandas as pd, requests

ТОКЕН = (os.environ.get("TELEGRAM_BOT_TOKEN") или os.environ.get("BOT_TOKEN")
         или os.environ.get("TELEGRAM_TOKEN") или "") # токен в среде рендеринга, никогда в коде
API = f"https://api.telegram.org/bot{TOKEN}"
ЛОТ = 0.10
SUBS = Path(__file__).with_name("subs.json")
KEYS = {"keyboard": [[{"text": "📊 СИГНАЛ"}, {"text": "🚀 ИМПУЛЬС"}],
                     [{"text": "💰 ЦЕНА"}, {"text": "📡 СТАТУС"}],
                     [{"text": "📰 НОВОСТИ"}, {"text": "🔄 ТРЕНД"}],
                     [{"text": "❓ ПОЧЕМУ НЕТ СИГНАЛА"}]],
        "resize_keyboard": True}
ОТКЛЮЧЕНИЕ = [("2026-12-23 15:30", "2026-12-23 16:30"),
            ("2026-12-24 15:30", "2026-12-24 16:15"),
            ("2026-12-25 00:00", "2026-12-26 00:00"),
            ("2027-01-08 15:30", "2027-01-08 16:30"),
            ("2027-01-13 15:30", "2027-01-13 16:30"),
            ("2027-01-14 15:30", "2027-01-14 16:15"),
            ("2027-01-27 20:30", "2027-01-27 22:00"),
            ("2027-01-28 15:30", "2027-01-28 16:30")]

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
                    np.where((mins>=900)&(mins<1140), "New York", ""))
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

def momentum_signal(df, i):
    r, p = df.iloc[i], df.iloc[i-1]
    if not r.session or pd.isna(r.ema50) or not r.vol_avg or r.adx < 18: return None
    if r.volume < 1.5 * r.vol_avg: return None
    body, rng = abs(r.close-r.open), max(r.high-r.low, 1e-9)
    покупка = (r.m15 > r.ema50 и r.slope > 0 и r.close > r.ema20 и r.ema20_slope > 0
           и r.close > p.high и 50 < r.rsi < 70 и r.close > r.open и body >= .5*rng)
    sell = (r.m15 < r.ema50 and r.slope < 0 and r.close < r.ema20 and r.ema20_slope < 0
            и r.close < p.low и 30 < r.rsi < 50 и r.close < r.open и body >= .5*rng)
    Возвращать "BUY", если покупка, иначе "SELL", если продажа, иначе None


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
        Попробуйте: return ImageFont.load_default(size=size)
        except TypeError: return ImageFont.load_default()
    def center(y, text, size, fill):
        d.text((W/2, y), text, font=font(size), fill=fill, anchor="mm")
    b, sell = scores(df, i)
    cx = W//2
    d.polygon([(cx-90,190),(cx-90,110),(cx-45,155),(cx,95),(cx+45,155),(cx+90,110),(cx+90,190)], fill=gold)
    d.rectangle([cx-90,190,cx+90,208], fill=gold)
    центр(270, "WALLY — XAUUSD", 58, золото)
    центр(370, ("ИМПУЛЬС - " если стратегия == "импульс" иначе "") + сторона, 84, акцент)
    центр(450, f"КУПИТЬ {b}/5 · ПРОДАТЬ {sell}/5 · {r.local:%H:%M}", 36, крем)
    d.line([140, 520, W-140, 520], fill=gold, width=3)
    строки = [(f"ENTRY: {entry-off:.2f}", cream), (f"SL: {sl-off:.2f}", (255,110,110)),
            (f"TP1: {entry-off+s*risk:.2f}", (120,255,170)),
            (f"TP2: {tp-off:.2f}", (120,255,170)),
            (f"TP3: {entry-off+s*3*risk:.2f}", (120,255,170))]
    y = 640
    для текста, столбец в строках:
        центр (у, текст, 66, столбец); у += 105
    center(y+20, f"LOT {LOT:.2f} - RISK AT SL: {risk*LOT*100:.0f}", 40, cream)
    если стратегия == "импульс":
        центр(y+90, "ранний вход - половинный размер", 34, золото)
    центр(H-90, "Цены Bybit - сначала демо", 32, (150,150,150))
    path = Path(__file__).with_name("signal_card.png"); img.save(path); return path

def caption(df, i, side, entry, strategy):
    off = offset(df); sl, tp, risk = levels(df, i, side, entry, strategy)
    lab = "⚡ ИМПУЛЬС " if Strategy == "импульс" else ""
    return (f"{'🟢' if side=='BUY' else '🔴'} {lab}{side} XAUUSD.s\n"
            f"Вход: {entry-off:.2f} · SL: {sl-off:.2f} · TP2: {tp-off:.2f}")


# ---------- новости (бесплатный RSS, ключ не требуется) ----------
NEWS_FEEDS = [
    "https://www.forexlive.com/feed/news",
    "https://feeds.marketwatch.com/marketwatch/topstories/",
    "https://www.federalreserve.gov/feeds/press_all.xml",
]
NEWS_WORDS = ("золото", "Федеральная резервная система", "ИПЦ", "инфляция", "отчет о занятости",
              "несельскохозяйственный", "заработная плата", "процентная ставка", "пауэлл", "доллар", "казначейство",
              "fomc", "gdp", "pce", "unemployment")

def fetch_news(limit=8):
    import xml.etree.ElementTree as ET
    items = []
    для URL в NEWS_FEEDS:
        попробуйте:
            r = requests.get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=15)
            root = ET.fromstring(r.content)
            for it in root.iter("item"):
                title = (it.findtext("title") or "").strip()
                low = title.lower()
                мусор = ("принудительное исполнение", "приглашает к обсуждению", "порог", "бывший сотрудник")
                если title and not any(j in low for j in junk) and \
                        any(w in low for w in NEWS_WORDS):
                    score = sum(w in low for w in ("gold", "cpi", "fomc", "powell",
                                "несельскохозяйственный сектор", "заработная плата", "процентная ставка", "инфляция"))
                    items.append((-score, title))
        кроме исключения:
            пароль
    seen, out = set(), []
    for _, t in sorted(items):
        если t не обнаружено:
            seen.add(t); out.append(t)
    return out[:limit]

def news_text():
    items = fetch_news()
    если не элементы:
        return "📰 Важных новостей по золоту и доллару сейчас нет."
    return "📰 НОВОСТИ (золото / доллар / ФРС)\n" + "\n".join("• " + t для t в элементах)

def trend_text(df):
    r = df.iloc[-1]
    сторона = "вверх 🟢" если r.m15 > r.ema50 иначе "вниз 🔴"
    Strength = "сильный" if r.adx >= 30 else "средний" if r.adx >= 20 else "слабый (флэт)"
    b, sell = scores(df, len(df) - 1)
    return (f"🔄 ТРЕНД M15: {side}, {strength} (ADX {r.adx:.0f})\n"
            f"Цена ≈ {r.close - offset(df):.2f} · EMA50 ≈ {r.ema50 - offset(df):.2f}\n"
            f"RSI {r.rsi:.0f} · ПОКУПКА {b}/5 · ПРОДАЖА {sell}/5")


def why_text(df):
    i = len(df) - 2; r = df.iloc[i]
    b, sell = scores(df, i)
    lines = [f"❓ ПОЧЕМУ НЕТ СИГНАЛА",
             f"Цена ≈ {r.close - offset(df):.2f} · сессия: {r.session or 'вне сессий'}",
             f"Тренд M15: {'вверх' if r.m15 > r.ema50 else 'вниз'} · ADX {r.adx:.0f} (нужно 30, импульс 20)",
             f"RSI {r.rsi:.0f} · ПОКУПКА {b}/5 · ПРОДАЖА {sell}/5"]
    if not r.session:
        lines.append("Причина: сейчас вне торговых сессий 10:00–13:00 и 15:00–19:00.")
    elif r.adx < 20:
        lines.append("Причина: тренд слабый, рынок во флэте. Ждём усиления.")
    elif r.adx < 30:
        lines.append("Причина: тренд есть, но не сильный. Основной сигнал ждёт ADX 30, возможен только импульс объёмом.")
    иначе:
        lines.append("Тренд сильный, ждём откат к EMA20 и подтверждающую свечу.")
    return "\n".join(lines)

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
    df = fetch(); i = len(df) - 2
    возраст = (pd.Timestamp.now(tz="UTC") - df.ts.iloc[i]).total_seconds() / 60
    Если возраст > 20: # данные за выходные / устаревшие данные: никогда не отображайте старый столбец в качестве сигнала
        b, s = scores(df, i)
        send(chat, f"Сейчас чистого сигнала нет (данные не свежие).\nКУПИТЬ {b}/5 · ПРОДАТЬ {s}/5"); возвращаться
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
    отправлено, день, количество, последний = set(), None, 0, None
    last_trend, seen_news = None, set()
    while True:
        попробуйте:
            now = pd.Timestamp.now(tz="Asia/Jerusalem"); mins = now.hour*60+now.minute
            if day != now.date(): day, count, last = now.date(), 0, None
            # Круглосуточный мониторинг 5 дней в неделю: изменение трендов + оповещения о важных новостях
            if now.weekday() < 5 and now.minute % 5 == 2:
                dfm = fetch(); rm = dfm.iloc[-2] # закрытая планка
                trend_now = "BUY" if rm.m15 > rm.ema50 + .25*rm.atr else "SELL" if rm.m15 < rm.ema50 - .25*rm.atr else last_trend
                chats = subs()
                chat_env = os.environ.get("TELEGRAM_CHAT_ID") or os.environ.get("CHAT_ID")
                если chat_env:
                    chats.add(int(chat_env))
                if last_trend and trend_now != last_trend and rm.adx >= 20:
                    для чата в чатах:
                        send(chat, f"🔄 СМЕНА ТРЕНДА M15: теперь {trend_now} "
                                   f"(ADX {rm.adx:.0f})\n" + trend_text(dfm))
                last_trend = trend_now
                fresh = [t for t in fetch_news(20) if t not in seen_news]
                if seen_news: # Первая загрузка после запуска только исходные данные, ничего не отправляет
                    для заголовка в свежем виде:
                        для чата в чатах:
                            send(chat, "📰 " + title)
                seen_news.update(fresh)
            if now.weekday() < 5 and now.minute % 5 == 3 and (600 <= mins <= 780 or 900 <= mins <= 1140):
                dfp = fetch(); ip = len(dfp) - 2; rp = dfp.iloc[ip]
                bp, sp = scores(dfp, ip)
                keyp = f"pre_{now:%Y-%m-%d_%H}"
                if rp.adx >= 20 and max(bp, sp) >= 4 and keyp not in sent:
                    sent.add(keyp)
                    chats = subs()
                    chat_env = os.environ.get("TELEGRAM_CHAT_ID") or os.environ.get("CHAT_ID")
                    Если chat_env: chats.add(int(chat_env))
                    для чата в чатах:
                        send(chat, "👀 ПОЧТИ СИГНАЛ: тренд меняется, ждём подтверждения.\n" +Why_text(dfp))
            if now.weekday() < 5 and now.minute % 5 == 1 and (600 <= mins <= 790 or 900 <= mins <= 1150):
                df = fetch(); i = len(df)-2
                возраст = (pd.Timestamp.now(tz="UTC") - df.ts.iloc[i]).total_seconds()/60
                side, strat = pick(df, i); key = f"{df.ts.iloc[i]}_{side}_{strat}"
                gap_ok = last is None or (now - last).total_seconds() >= 3600
                if side and age <= 20 and key not in sent and count < 5 and gap_ok:
                    sent.add(key); count += 1; last = now
                    entry = float(df.close.iloc[i])
                    cap = caption(df, i, side, entry, strat)
                    try: pic = card(df, i, side, entry, strat)
                    за исключением исключения: pic = None
                    chats = subs()
                    chat_env = os.environ.get("TELEGRAM_CHAT_ID") or os.environ.get("CHAT_ID")
                    если chat_env:
                        chats.add(int(chat_env))
                    для чата в чатах:
                        photo(chat, pic, cap) if pic else send(chat, cap)
        except Exception as e: print("auto error:", e)
        time.sleep(30)

def handle(chat, text):
    s = subs()
    если текст == "/start":
        s.add(chat); SUBS.write_text(json.dumps(sorted(s)))
        send(chat, "🔔 Автосигналы по золоту включены.\nПн–пт 10:00–13:00 и 15:00–19:00.")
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
    текст elif в ("/news", "📰 НОВОСТИ"): send(chat, news_text())
    elif text in ("/trend", "🔄 ТРЕНД"): send(chat, trend_text(fetch()))
    текст elif в ("/why", "❓ ПОЧЕМУ НЕТ СИГНАЛА"): send(chat,Why_text(fetch()))
    else: send(chat, "Команды: /signal /impulse /price /status /news /trend /stop")

def health(): # Веб-сервис рендеринга должен прослушивать порт $PORT, иначе развертывание завершится неудачей
    from http.server import BaseHTTPRequestHandler, HTTPServer
    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200); self.end_headers(); self.wfile.write(b"OK")
        def log_message(self, *a): pass
    HTTPServer(("0.0.0.0", int(os.environ.get("PORT", "10000"))), H).serve_forever()

если __name__ == "__main__":
    Если TOKEN отсутствует: вызвать SystemExit("Установить BOT_TOKEN в среде рендеринга.")
    threading.Thread(target=health, daemon=True).start()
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
