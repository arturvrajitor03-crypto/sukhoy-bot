import os, json, time, logging, asyncio
from datetime import datetime, timezone

import requests
import pandas as pd
from telegram import Update
from telegram.ext import Application, CommandHandler, ContextTypes

# GOLD AI PRO — Render Webhook edition
# Market feed: Yahoo Finance GC=F (gold futures proxy, NOT broker XAU/USD)

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
WEBHOOK_URL = os.getenv("WEBHOOK_URL", "").strip().rstrip("/")
PORT = int(os.getenv("PORT", "10000"))
SYMBOL = os.getenv("YAHOO_SYMBOL", "GC=F")
AUTO_SECONDS = 900
NEWS_SECONDS = 300
NEWS_URL = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"
NEWS_CACHE = {"at": 0, "items": []}
LAST_NEWS_ALERTS = set()
LAST_IMPULSE_KEY = None
SUBSCRIBERS_FILE = "subscribers.json"
CACHE = {}
LAST_AUTO_KEY = None

logging.basicConfig(level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("GOLD_AI_PRO")
session = requests.Session()
session.headers.update({"User-Agent": "Mozilla/5.0"})


class DataError(Exception):
    pass


def subscribers():
    try:
        with open(SUBSCRIBERS_FILE, encoding="utf-8") as f:
            return set(int(x) for x in json.load(f))
    except Exception:
        return set()


def save_subscribers(items):
    with open(SUBSCRIBERS_FILE, "w", encoding="utf-8") as f:
        json.dump(sorted(items), f)


def candles(interval, period):
    key = (interval, period)
    now = time.time()
    old = CACHE.get(key)
    if old and now - old["at"] < 180:
        return old["df"].copy()
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{SYMBOL}"
    try:
        r = session.get(url, params={"interval": interval, "range": period}, timeout=20)
        r.raise_for_status()
        data = r.json()["chart"]
        if data.get("error"):
            raise DataError(str(data["error"]))
        result = data["result"][0]
        q = result["indicators"]["quote"][0]
        df = pd.DataFrame({
            "time": pd.to_datetime(result["timestamp"], unit="s", utc=True),
            "open": q["open"], "high": q["high"],
            "low": q["low"], "close": q["close"],
        }).dropna()
        df = df.sort_values("time").reset_index(drop=True)
        if len(df) > 1:
            df = df.iloc[:-1].copy()  # discard unfinished candle
        if len(df) < 55:
            raise DataError(f"Мало свечей {interval}: {len(df)}")
        CACHE[key] = {"at": now, "df": df.copy()}
        return df
    except Exception as e:
        if old and now - old["at"] < 1800:
            log.warning("Using cached candles: %s", e)
            return old["df"].copy()
        raise DataError(f"Не удалось получить данные Yahoo Finance: {e}")


def timeframe(tf):
    if tf == "M5":
        return candles("5m", "5d")
    if tf == "M15":
        return candles("15m", "5d")
    if tf == "H1":
        return candles("60m", "1mo")
    if tf == "H4":
        h1 = timeframe("H1")
        df = h1.set_index("time").resample("4h").agg({
            "open": "first", "high": "max", "low": "min", "close": "last"
        }).dropna().reset_index()
        if len(df) > 1:
            df = df.iloc[:-1].copy()
        return df
    raise ValueError("Unknown timeframe")



def economic_news():
    """Fetch this week's public Forex Factory calendar; no API key required."""
    now = time.time()
    if NEWS_CACHE["items"] and now - NEWS_CACHE["at"] < 300:
        return NEWS_CACHE["items"]
    try:
        response = session.get(NEWS_URL, timeout=15)
        response.raise_for_status()
        raw = response.json()
        items = []
        for item in raw if isinstance(raw, list) else []:
            if str(item.get("country", "")).upper() != "USD":
                continue
            if str(item.get("impact", "")).lower() != "high":
                continue
            date_text = item.get("date") or item.get("datetime")
            if not date_text:
                continue
            try:
                dt = datetime.fromisoformat(str(date_text).replace("Z", "+00:00"))
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                dt = dt.astimezone(timezone.utc)
            except Exception:
                continue
            items.append({"time": dt, "title": str(item.get("title", "Важная новость США")),
                          "forecast": str(item.get("forecast", "—")),
                          "previous": str(item.get("previous", "—"))})
        NEWS_CACHE.update({"at": now, "items": items})
        return items
    except Exception as exc:
        log.warning("Economic calendar unavailable: %s", exc)
        if NEWS_CACHE["items"]:
            return NEWS_CACHE["items"]
        raise DataError("Не удалось загрузить экономический календарь")


def news_text():
    items = economic_news()
    now = datetime.now(timezone.utc)
    upcoming = [x for x in items if -15 <= (x["time"]-now).total_seconds()/60 <= 24*60]
    if not upcoming:
        return "🗓 Важных новостей USD на ближайшие 24 часа в календаре не найдено.\nИсточник: календарь Forex Factory."
    lines = ["🗓 ВАЖНЫЕ НОВОСТИ США (USD)"]
    for item in sorted(upcoming, key=lambda z: z["time"])[:12]:
        mins = int((item["time"]-now).total_seconds()/60)
        when = "УЖЕ ВЫШЛА" if mins < 0 else (f"через {mins} мин." if mins < 60 else item["time"].strftime("%d.%m %H:%M UTC"))
        lines.append(f"• {item['title']} — {when}\n  Прогноз: {item['forecast']} | Пред.: {item['previous']}")
    lines.append("\nНовость сама по себе не показывает направление сделки. Ждём реакцию цены.")
    return "\n".join(lines)


def detect_impulse():
    """Detect a completed M5 candle with unusually large body and range."""
    d = candles("5m", "5d").copy()
    if len(d) < 30:
        return None
    prev = d.iloc[:-1]
    # ATR is calculated from completed candles only.
    pc = prev.close
    tr = pd.concat([prev.high-prev.low, (prev.high-pc.shift()).abs(),
                    (prev.low-pc.shift()).abs()], axis=1).max(axis=1)
    atr = float(tr.ewm(alpha=1/14, adjust=False).mean().iloc[-1])
    x = d.iloc[-1]
    body = abs(float(x.close)-float(x.open))
    candle_range = float(x.high)-float(x.low)
    if atr <= 0 or candle_range <= 0:
        return None
    body_ratio = body/candle_range
    if candle_range < 1.6*atr or body < 1.0*atr or body_ratio < 0.65:
        return None
    direction = "ВВЕРХ ↑" if x.close > x.open else "ВНИЗ ↓"
    return {"direction": direction, "time": x.time, "open": float(x.open),
            "close": float(x.close), "range_atr": candle_range/atr,
            "body_atr": body/atr, "key": str(x.time)}


def evaluate(raw):
    d = raw.copy()
    c = d.close
    d["e20"] = c.ewm(span=20, adjust=False).mean()
    d["e50"] = c.ewm(span=50, adjust=False).mean()
    d["e200"] = c.ewm(span=200, adjust=False).mean()
    delta = c.diff()
    gain = delta.clip(lower=0).ewm(alpha=1/14, adjust=False).mean()
    loss = (-delta.clip(upper=0)).ewm(alpha=1/14, adjust=False).mean()
    d["rsi"] = 100 - 100 / (1 + gain / loss.replace(0, 1e-10))
    macd = c.ewm(span=12, adjust=False).mean() - c.ewm(span=26, adjust=False).mean()
    d["macd"] = macd
    d["msig"] = macd.ewm(span=9, adjust=False).mean()
    prev = c.shift()
    tr = pd.concat([d.high-d.low, (d.high-prev).abs(), (d.low-prev).abs()], axis=1).max(axis=1)
    d["atr"] = tr.ewm(alpha=1/14, adjust=False).mean()
    x = d.iloc[-1]
    score, reasons = 0, []
    tests = [
        (x.e20 > x.e50, "EMA20 выше EMA50", "EMA20 ниже EMA50"),
        (x.e50 > x.e200, "EMA50 выше EMA200", "EMA50 ниже EMA200"),
        (x.close > x.e20, "цена выше EMA20", "цена ниже EMA20"),
        (x.macd > x.msig, "MACD бычий", "MACD медвежий"),
    ]
    for ok, yes, no in tests:
        score += 1 if ok else -1
        reasons.append(yes if ok else no)
    if x.rsi >= 53:
        score += 1; reasons.append(f"RSI {x.rsi:.1f}: вверх")
    elif x.rsi <= 47:
        score -= 1; reasons.append(f"RSI {x.rsi:.1f}: вниз")
    else:
        reasons.append(f"RSI {x.rsi:.1f}: нейтральный")
    prev20 = d.iloc[-21:-1]
    if x.close > prev20.high.max():
        score += 1; reasons.append("пробой максимума 20 свечей")
    elif x.close < prev20.low.min():
        score -= 1; reasons.append("пробой минимума 20 свечей")
    else:
        reasons.append("цена внутри диапазона")
    return {"score": int(score), "price": float(x.close), "atr": float(d.atr.iloc[-1]),
            "rsi": float(x.rsi), "time": x.time, "reasons": reasons}


def analyze():
    f = {t: evaluate(timeframe(t)) for t in ("M5", "M15", "H1", "H4")}
    a, b, c, d = (f[t] for t in ("M5", "M15", "H1", "H4"))
    total = a["score"] + 2*b["score"] + 1.5*c["score"] + d["score"]
    side = "WAIT"
    if total >= 14 and a["score"] >= 2 and b["score"] >= 3 and c["score"] >= 0 and d["score"] >= -1:
        side = "BUY"
    elif total <= -14 and a["score"] <= -2 and b["score"] <= -3 and c["score"] <= 0 and d["score"] <= 1:
        side = "SELL"
    last = max(v["time"] for v in f.values())
    age = max(0, int((datetime.now(timezone.utc)-last).total_seconds()/60))
    if age > 90:
        side = "WAIT"
    entry, atr = a["price"], a["atr"]
    sl = t1 = t2 = t3 = None
    if side == "BUY":
        sl = entry - 1.5*atr
        risk = entry-sl
        t1, t2, t3 = entry+risk, entry+1.8*risk, entry+2.5*risk
    elif side == "SELL":
        sl = entry + 1.5*atr
        risk = sl-entry
        t1, t2, t3 = entry-risk, entry-1.8*risk, entry-2.5*risk
    return {"side": side, "frames": f, "total": total, "entry": entry,
            "sl": sl, "t1": t1, "t2": t2, "t3": t3, "age": age,
            "key": f"{side}-{a['time']}", "now": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")}


def render(x):
    f=x["frames"]
    title={"BUY":"🟢 BUY — ПОКУПКА","SELL":"🔴 SELL — ПРОДАЖА","WAIT":"🟡 WAIT — ЖДАТЬ"}[x["side"]]
    out=["🥇 GOLD AI PRO — ACTIVE",title,
         "Данные: GC=F (фьючерсный ориентир, не котировка брокера XAUUSD)",
         f"Время: {x['now']} | Свежесть свечи: {x['age']} мин.",
         f"M5: {f['M5']['score']:+d}/6 | RSI {f['M5']['rsi']:.1f}",
         f"M15: {f['M15']['score']:+d}/6 | RSI {f['M15']['rsi']:.1f}",
         f"H1: {f['H1']['score']:+d}/6 | RSI {f['H1']['rsi']:.1f}",
         f"H4: {f['H4']['score']:+d}/6 | RSI {f['H4']['rsi']:.1f}",
         f"Общий балл: {x['total']:+.1f}", f"Цена GC=F: {x['entry']:.2f}"]
    if x["side"] != "WAIT":
        out += [f"Вход ориентир: {x['entry']:.2f}",f"SL: {x['sl']:.2f}",
                f"TP1: {x['t1']:.2f}",f"TP2: {x['t2']:.2f}",f"TP3: {x['t3']:.2f}"]
    else:
        out += ["Нет достаточного подтверждения — сделку не открывать."]
    out += ["", "Причины M15:", *["• "+r for r in f["M15"]["reasons"]],
            "", "⚠️ GC=F — фьючерсный ориентир, цена отличается от брокерского XAU/USD. "
            "Сверяй котировку и спред. Сигнал не гарантирует прибыль.",
            "Импульсы и календарь новостей — отдельные предупреждения, не команда входить."]
    return "\n".join(out)


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "🥇 GOLD AI PRO запущен!\n\n"
        "/signal — анализ сейчас\n/status — статус\n"
        "/auto_on — авто-сигналы каждые 15 минут\n"
        "/auto_off — отключить\n/news — важные новости USD\n/help — помощь"
    )


async def signal(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = await update.message.reply_text("⏳ Анализирую золото...")
    try:
        x = await asyncio.to_thread(analyze)
        await msg.edit_text(render(x))
    except Exception as e:
        log.exception("Signal error")
        await msg.edit_text(f"⚠️ Ошибка данных/анализа:\n{e}")


async def news_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    try:
        await update.message.reply_text(await asyncio.to_thread(news_text))
    except Exception as exc:
        await update.message.reply_text(f"⚠️ Календарь временно недоступен: {exc}")


async def status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "GOLD AI PRO: работает\nРежим: ACTIVE\nИсточник котировок: Yahoo Finance chart\n"
        "Символ: GC=F (фьючерсный ориентир, не брокерский XAUUSD)\n"
        "Новости: календарь Forex Factory, важные события USD\n"
        f"Webhook: {'настроен' if WEBHOOK_URL else 'нет WEBHOOK_URL'}\n"
        f"Авто-подписчиков: {len(subscribers())}"
    )


async def auto_on(update: Update, context: ContextTypes.DEFAULT_TYPE):
    s=subscribers(); s.add(update.effective_chat.id); save_subscribers(s)
    await update.message.reply_text("✅ Авто-сигналы включены. Проверка каждые 15 минут.")


async def auto_off(update: Update, context: ContextTypes.DEFAULT_TYPE):
    s=subscribers(); s.discard(update.effective_chat.id); save_subscribers(s)
    await update.message.reply_text("🔕 Авто-сигналы выключены.")


async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "/signal — получить анализ\n/status — статус\n"
        "/auto_on — включить авто-сигналы\n/auto_off — выключить авто-сигналы\n"
        "/news — календарь важных новостей USD\n\n"
        "Индикаторы: EMA20/50/200, RSI, MACD, ATR, пробой диапазона."
    )


async def auto_job(context: ContextTypes.DEFAULT_TYPE):
    global LAST_AUTO_KEY
    s=subscribers()
    if not s: return
    try:
        x=await asyncio.to_thread(analyze)
        if x["side"] not in ("BUY","SELL") or x["key"] == LAST_AUTO_KEY: return
        LAST_AUTO_KEY=x["key"]
        for chat in s:
            try: await context.bot.send_message(chat_id=chat, text=render(x))
            except Exception: log.exception("Auto message failed for %s",chat)
    except Exception: log.exception("Auto scan failed")


async def news_impulse_job(context: ContextTypes.DEFAULT_TYPE):
    global LAST_IMPULSE_KEY
    chats = subscribers()
    if not chats:
        return
    # Alert about high-impact USD releases 30 minutes before and 5 minutes after.
    try:
        items = await asyncio.to_thread(economic_news)
        now = datetime.now(timezone.utc)
        for item in items:
            delta = (item["time"]-now).total_seconds()/60
            if -5 <= delta <= 30:
                key = f"{item['title']}|{item['time'].isoformat()}"
                if key in LAST_NEWS_ALERTS:
                    continue
                LAST_NEWS_ALERTS.add(key)
                when = "уже опубликована" if delta < 0 else f"через {int(delta)} мин."
                msg = (f"🚨 ВАЖНАЯ НОВОСТЬ USD\n{item['title']}\n"
                       f"Время: {item['time'].strftime('%H:%M UTC')} ({when})\n"
                       "⚠️ Возможна высокая волатильность золота. Не угадывай направление — дождись реакции цены.")
                for chat in chats:
                    await context.bot.send_message(chat_id=chat, text=msg)
        # Keep memory bounded.
        if len(LAST_NEWS_ALERTS) > 300:
            LAST_NEWS_ALERTS.clear()
    except Exception:
        log.exception("News calendar scan failed")
    # Alert only after an unusually large completed M5 candle.
    try:
        impulse = await asyncio.to_thread(detect_impulse)
        if impulse and impulse["key"] != LAST_IMPULSE_KEY:
            LAST_IMPULSE_KEY = impulse["key"]
            msg = (f"⚡ СИЛЬНЫЙ ИМПУЛЬС {impulse['direction']}\n"
                   f"GC=F: {impulse['open']:.2f} → {impulse['close']:.2f}\n"
                   f"Размер свечи: {impulse['range_atr']:.1f} ATR; тело: {impulse['body_atr']:.1f} ATR\n"
                   "Это обнаружение движения, а не прогноз продолжения. Проверь XAUUSD в MT5 и не входи вслед за длинной свечой без отката/подтверждения.")
            for chat in chats:
                await context.bot.send_message(chat_id=chat, text=msg)
    except Exception:
        log.exception("Impulse scan failed")


async def post_init(app: Application):
    app.job_queue.run_repeating(auto_job, interval=AUTO_SECONDS, first=60, name="gold-auto")
    app.job_queue.run_repeating(news_impulse_job, interval=NEWS_SECONDS, first=90, name="news-impulse")
    log.info("GOLD AI PRO webhook app initialized")


def main():
    if not BOT_TOKEN:
        raise RuntimeError("Добавь BOT_TOKEN в Render Environment.")
    if not WEBHOOK_URL.startswith("https://"):
        raise RuntimeError("Добавь WEBHOOK_URL=https://ИМЯ-СЕРВИСА.onrender.com в Render Environment.")
    path = BOT_TOKEN.split(":")[0]
    app=(Application.builder().token(BOT_TOKEN).post_init(post_init).build())
    app.add_handler(CommandHandler("start",start))
    app.add_handler(CommandHandler("signal",signal))
    app.add_handler(CommandHandler("status",status))
    app.add_handler(CommandHandler("news",news_cmd))
    app.add_handler(CommandHandler("auto_on",auto_on))
    app.add_handler(CommandHandler("auto_off",auto_off))
    app.add_handler(CommandHandler("help",help_cmd))
    log.info("Starting webhook server on port %s",PORT)
    app.run_webhook(listen="0.0.0.0",port=PORT,url_path=path,
        webhook_url=f"{WEBHOOK_URL}/{path}",drop_pending_updates=True,
        allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
