import os
import json
import time
import logging
import asyncio
from datetime import datetime, timezone

import requests
import pandas as pd
from telegram import Update, ReplyKeyboardMarkup
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    ContextTypes,
    filters,
)

# ============================================================
# GOLD AI PRO 7.1 ELITE — SNIPER PRO
# Virtual TP/SL tracking. Does NOT place orders at a broker.
# ============================================================

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
OWNER_ID = int(os.getenv("OWNER_TELEGRAM_ID", "8131803573"))

# Yahoo GC=F is a gold futures quote, NOT the exact XAUUSD quote
# from your broker. Change this only if you know a Yahoo symbol
# that matches the instrument you want to monitor.
YAHOO_SYMBOL = os.getenv("YAHOO_SYMBOL", "GC=F").strip()

STATE_FILE = os.getenv("STATE_FILE", "gold_ai_state.json")
TIMEZONE = timezone.utc

# Gold quote step: 0.01 = one point in this bot's display.
PIP_SIZE = float(os.getenv("GOLD_PIP_SIZE", "0.01"))
CONTRACT_SIZE_OZ = float(os.getenv("GOLD_CONTRACT_SIZE_OZ", "100"))
DEFAULT_LOT = float(os.getenv("DEFAULT_LOT", "0.01"))

MAX_DATA_AGE_MINUTES = 15
MIN_SIGNAL_SCORE = 75
AUTO_INTERVAL_SECONDS = 300
TRACK_INTERVAL_SECONDS = 30

logging.basicConfig(
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger("GOLD_AI_PRO")

keyboard = ReplyKeyboardMarkup(
    [
        ["🎯 SNIPER", "📊 ПОЛНЫЙ АНАЛИЗ"],
        ["📈 BUY / SELL", "📋 СТАТИСТИКА"],
        ["📂 ОТКРЫТЫЕ СДЕЛКИ", "📜 ИСТОРИЯ"],
        ["⚙️ НАСТРОЙКИ", "ℹ️ ПОМОЩЬ"],
    ],
    resize_keyboard=True,
)

state_lock = asyncio.Lock()


def now_utc():
    return datetime.now(timezone.utc)


def load_state():
    if not os.path.exists(STATE_FILE):
        return {"signals": [], "trades": [], "last_auto_key": None}
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        data.setdefault("signals", [])
        data.setdefault("trades", [])
        data.setdefault("last_auto_key", None)
        return data
    except Exception:
        logger.exception("Не удалось прочитать файл состояния")
        return {"signals": [], "trades": [], "last_auto_key": None}


STATE = load_state()


def save_state():
    temp = STATE_FILE + ".tmp"
    with open(temp, "w", encoding="utf-8") as f:
        json.dump(STATE, f, ensure_ascii=False, indent=2)
    os.replace(temp, STATE_FILE)


def fmt_price(value):
    return f"{float(value):.2f}"


def points_between(price_a, price_b):
    """Number of 0.01 quote steps between two gold prices."""
    return (float(price_b) - float(price_a)) / PIP_SIZE


def money_pnl(points, lot=DEFAULT_LOT):
    """Approximate USD P/L: price delta * ounces per lot * lot size."""
    price_delta = float(points) * PIP_SIZE
    return price_delta * CONTRACT_SIZE_OZ * float(lot)


def yahoo_chart(interval, range_value):
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{YAHOO_SYMBOL}"
    params = {"interval": interval, "range": range_value, "includePrePost": "false"}
    headers = {"User-Agent": "Mozilla/5.0"}
    response = requests.get(url, params=params, headers=headers, timeout=20)
    response.raise_for_status()
    payload = response.json()
    result = payload.get("chart", {}).get("result")
    if not result:
        error = payload.get("chart", {}).get("error")
        raise RuntimeError(f"Yahoo Finance не вернул данные: {error}")
    item = result[0]
    timestamps = item.get("timestamp") or []
    quote = item["indicators"]["quote"][0]
    df = pd.DataFrame({
        "Open": quote.get("open", []),
        "High": quote.get("high", []),
        "Low": quote.get("low", []),
        "Close": quote.get("close", []),
        "Volume": quote.get("volume", []),
    }, index=pd.to_datetime(timestamps, unit="s", utc=True))
    df = df.dropna(subset=["Open", "High", "Low", "Close"])
    df = df[~df.index.duplicated(keep="last")].sort_index()
    if df.empty:
        raise RuntimeError("Пустые котировки Yahoo Finance")
    return df


def only_closed_candles(df, minutes):
    """Drop the candle that is still forming."""
    if df.empty:
        return df
    current = pd.Timestamp.now(tz="UTC")
    candle_end = df.index[-1] + pd.Timedelta(minutes=minutes)
    if candle_end > current:
        return df.iloc[:-1].copy()
    return df.copy()


def add_indicators(df):
    df = df.copy()
    close = df["Close"]
    df["EMA20"] = close.ewm(span=20, adjust=False).mean()
    df["EMA50"] = close.ewm(span=50, adjust=False).mean()
    df["EMA200"] = close.ewm(span=200, adjust=False).mean()

    delta = close.diff()
    gain = delta.clip(lower=0).ewm(alpha=1/14, adjust=False).mean()
    loss = (-delta.clip(upper=0)).ewm(alpha=1/14, adjust=False).mean()
    rs = gain / loss.replace(0, pd.NA)
    df["RSI"] = 100 - (100 / (1 + rs))
    df["RSI"] = df["RSI"].fillna(50)

    ema12 = close.ewm(span=12, adjust=False).mean()
    ema26 = close.ewm(span=26, adjust=False).mean()
    df["MACD"] = ema12 - ema26
    df["MACD_SIGNAL"] = df["MACD"].ewm(span=9, adjust=False).mean()

    prev_close = close.shift(1)
    tr = pd.concat([
        df["High"] - df["Low"],
        (df["High"] - prev_close).abs(),
        (df["Low"] - prev_close).abs(),
    ], axis=1).max(axis=1)
    df["ATR"] = tr.ewm(alpha=1/14, adjust=False).mean()

    typical = (df["High"] + df["Low"] + df["Close"]) / 3
    volume = df["Volume"].fillna(0)
    if volume.sum() > 0:
        df["VWAP"] = (typical * volume).cumsum() / volume.cumsum().replace(0, pd.NA)
        df["VWAP"] = df["VWAP"].ffill().fillna(typical)
    else:
        df["VWAP"] = typical.rolling(20, min_periods=1).mean()
    return df.dropna()


def timeframe_bias(df):
    if len(df) < 30:
        return "NEUTRAL", 0
    r = df.iloc[-1]
    score = 0
    if r["Close"] > r["EMA20"] > r["EMA50"]:
        score += 2
    elif r["Close"] < r["EMA20"] < r["EMA50"]:
        score -= 2
    if r["EMA50"] > r["EMA200"]:
        score += 1
    elif r["EMA50"] < r["EMA200"]:
        score -= 1
    if r["MACD"] > r["MACD_SIGNAL"]:
        score += 1
    elif r["MACD"] < r["MACD_SIGNAL"]:
        score -= 1
    if score >= 2:
        return "BUY", score
    if score <= -2:
        return "SELL", score
    return "NEUTRAL", score


def market_structure(df):
    if len(df) < 12:
        return "НЕДОСТАТОЧНО ДАННЫХ"
    recent = df.iloc[-12:]
    previous = df.iloc[-24:-12] if len(df) >= 24 else df.iloc[:-12]
    if previous.empty:
        return "НЕЙТРАЛЬНО"
    prev_high = previous["High"].max()
    prev_low = previous["Low"].min()
    last_close = recent["Close"].iloc[-1]
    if last_close > prev_high:
        return "BOS ВВЕРХ"
    if last_close < prev_low:
        return "BOS ВНИЗ"
    return "СТРУКТУРА НЕ ПОДТВЕРЖДЕНА"


def detect_fvg(df):
    if len(df) < 3:
        return "НЕТ ДАННЫХ"
    a = df.iloc[-3]
    c = df.iloc[-1]
    if c["Low"] > a["High"]:
        return "БЫЧИЙ FVG"
    if c["High"] < a["Low"]:
        return "МЕДВЕЖИЙ FVG"
    return "FVG НЕ ОБНАРУЖЕН"


def analyze_market():
    m5_raw = yahoo_chart("5m", "1d")
    m15_raw = yahoo_chart("15m", "5d")
    h1_raw = yahoo_chart("60m", "1mo")

    m5 = add_indicators(only_closed_candles(m5_raw, 5))
    m15 = add_indicators(only_closed_candles(m15_raw, 15))
    h1 = add_indicators(only_closed_candles(h1_raw, 60))

    h4_raw = h1_raw.resample("4h").agg({
        "Open": "first", "High": "max", "Low": "min",
        "Close": "last", "Volume": "sum"
    }).dropna()
    h4 = add_indicators(h4_raw)

    if min(len(m5), len(m15), len(h1), len(h4)) < 30:
        raise RuntimeError("Недостаточно закрытых свечей для анализа")

    frames = {"M5": m5, "M15": m15, "H1": h1, "H4": h4}
    biases = {name: timeframe_bias(df) for name, df in frames.items()}

    latest = m5.iloc[-1]
    quote_time = m5.index[-1].to_pydatetime()
    age = (now_utc() - quote_time).total_seconds() / 60

    buy_votes = sum(1 for bias, _ in biases.values() if bias == "BUY")
    sell_votes = sum(1 for bias, _ in biases.values() if bias == "SELL")

    direction = "BUY" if buy_votes > sell_votes else "SELL" if sell_votes > buy_votes else "WAIT"
    vote_count = max(buy_votes, sell_votes)
    score = int(min(95, 55 + vote_count * 9))

    reasons = []
    if direction == "BUY":
        reasons.append("Большинство таймфреймов смотрит вверх")
    elif direction == "SELL":
        reasons.append("Большинство таймфреймов смотрит вниз")
    else:
        reasons.append("Нет согласованного направления")

    if latest["RSI"] >= 70:
        reasons.append("RSI в зоне перекупленности")
    elif latest["RSI"] <= 30:
        reasons.append("RSI в зоне перепроданности")
    elif direction == "BUY" and latest["RSI"] > 50:
        reasons.append("RSI поддерживает рост")
    elif direction == "SELL" and latest["RSI"] < 50:
        reasons.append("RSI поддерживает снижение")

    if latest["Close"] > latest["VWAP"]:
        reasons.append("Цена выше VWAP")
    else:
        reasons.append("Цена ниже VWAP")

    structure = market_structure(m15)
    fvg = detect_fvg(m15)

    # Never produce a tradable signal from stale quotes.
    if age > MAX_DATA_AGE_MINUTES:
        action = "WAIT"
        reasons.append("КОТИРОВКИ УСТАРЕЛИ")
    elif direction == "WAIT" or score < MIN_SIGNAL_SCORE:
        action = "WAIT"
        reasons.append("Недостаточно подтверждений")
    elif direction == "BUY" and latest["RSI"] < 50:
        action = "WAIT"
        reasons.append("RSI не подтверждает BUY")
    elif direction == "SELL" and latest["RSI"] > 50:
        action = "WAIT"
        reasons.append("RSI не подтверждает SELL")
    else:
        action = direction

    price = float(latest["Close"])
    atr = max(float(latest["ATR"]), PIP_SIZE * 10)
    sl_distance = max(atr * 1.2, PIP_SIZE * 30)
    tp1_distance = max(atr * 1.0, PIP_SIZE * 25)
    tp2_distance = max(atr * 1.8, PIP_SIZE * 45)
    tp3_distance = max(atr * 2.6, PIP_SIZE * 65)

    if action == "BUY":
        sl = price - sl_distance
        tp1, tp2, tp3 = price + tp1_distance, price + tp2_distance, price + tp3_distance
    elif action == "SELL":
        sl = price + sl_distance
        tp1, tp2, tp3 = price - tp1_distance, price - tp2_distance, price - tp3_distance
    else:
        sl = tp1 = tp2 = tp3 = None

    return {
        "symbol": YAHOO_SYMBOL,
        "action": action,
        "direction": direction,
        "score": score,
        "price": price,
        "sl": sl, "tp1": tp1, "tp2": tp2, "tp3": tp3,
        "rsi": float(latest["RSI"]),
        "atr": float(latest["ATR"]),
        "age": age,
        "quote_time": quote_time.isoformat(),
        "biases": biases,
        "structure": structure,
        "fvg": fvg,
        "reasons": reasons,
        "time": now_utc().isoformat(),
    }


def format_signal(data):
    action = data["action"]
    emoji = "🟢" if action == "BUY" else "🔴" if action == "SELL" else "🟡"
    lines = [
        "🥇 GOLD AI PRO 7.1 — SNIPER PRO",
        "━━━━━━━━━━━━━━━━━━",
        f"{emoji} {action} — " + ("ПОКУПКА" if action == "BUY" else "ПРОДАЖА" if action == "SELL" else "ОЖИДАНИЕ"),
        "━━━━━━━━━━━━━━━━━━",
        f"💰 Цена: {fmt_price(data['price'])}",
        f"🎯 Оценка модели: {data['score']}/100",
        f"⏱ Свежесть: {data['age']:.1f} мин.",
        f"📊 RSI: {data['rsi']:.1f} | ATR: {data['atr']:.2f}",
        "",
        "📡 ТАЙМФРЕЙМЫ",
    ]
    for name in ("M5", "M15", "H1", "H4"):
        bias, score = data["biases"][name]
        lines.append(f"{name}: {bias} ({score:+d})")

    lines += [
        "",
        "🧠 СТРУКТУРА",
        f"Структура: {data['structure']}",
        f"FVG: {data['fvg']}",
        "",
        "🔎 ПРИЧИНЫ",
    ]
    lines.extend([f"• {reason}" for reason in data["reasons"]])

    if action in ("BUY", "SELL"):
        lines += [
            "",
            "🎯 ТОРГОВЫЙ ПЛАН",
            f"Вход: {fmt_price(data['price'])}",
            f"SL: {fmt_price(data['sl'])}",
            f"TP1: {fmt_price(data['tp1'])}",
            f"TP2: {fmt_price(data['tp2'])}",
            f"TP3: {fmt_price(data['tp3'])}",
            "",
            f"📏 Шаг расчёта: {PIP_SIZE:.2f} за 1 пункт",
            f"Размер лота для расчёта P/L: {DEFAULT_LOT:g}",
            "",
            "⚠️ Сделка отслеживается виртуально. Ордера брокеру не отправляются.",
        ]
    else:
        lines += [
            "",
            "⛔ ВХОД НЕ ПОДТВЕРЖДЁН",
            "Не открывать сделку по этому анализу.",
        ]

    lines += [
        "",
        "━━━━━━━━━━━━━━━━━━",
        f"Источник: Yahoo Finance | {data['symbol']}",
        "Оценка модели не является вероятностью прибыли.",
    ]
    return "\n".join(lines)


async def send_analysis(chat_id, context, create_trade=False):
    try:
        data = await asyncio.to_thread(analyze_market)
        message = format_signal(data)
        await context.bot.send_message(chat_id=chat_id, text=message)
        if create_trade and data["action"] in ("BUY", "SELL"):
            trade = {
                "id": int(time.time()),
                "symbol": data["symbol"],
                "side": data["action"],
                "entry": data["price"],
                "sl": data["sl"],
                "initial_sl": data["sl"],
                "tp1": data["tp1"],
                "tp2": data["tp2"],
                "tp3": data["tp3"],
                "tp1_hit": False,
                "tp2_hit": False,
                "tp3_hit": False,
                "sl_moved_to_be": False,
                "status": "OPEN",
                "lot": DEFAULT_LOT,
                "opened_at": now_utc().isoformat(),
                "last_checked": None,
                "result_points": None,
            }
            STATE["trades"].append(trade)
            STATE["signals"].append({
                "time": trade["opened_at"], "side": trade["side"],
                "entry": trade["entry"], "score": data["score"]
            })
            save_state()
            await context.bot.send_message(
                chat_id=chat_id,
                text=f"📌 Виртуальная сделка #{trade['id']} добавлена в сопровождение.\n"
                     "После TP1 бот отметит цель и виртуально перенесёт SL в безубыток."
            )
        return data
    except Exception as exc:
        logger.exception("Ошибка анализа")
        await context.bot.send_message(
            chat_id=chat_id,
            text=f"⚠️ Не удалось выполнить анализ: {exc}"
        )
        return None


def active_trades():
    return [t for t in STATE["trades"] if t.get("status") == "OPEN"]


def hit_levels(trade, candle):
    side = trade["side"]
    high = float(candle["High"])
    low = float(candle["Low"])
    if side == "BUY":
        sl_hit = low <= float(trade["sl"])
        tp1_hit = high >= float(trade["tp1"])
        tp2_hit = high >= float(trade["tp2"])
        tp3_hit = high >= float(trade["tp3"])
    else:
        sl_hit = high >= float(trade["sl"])
        tp1_hit = low <= float(trade["tp1"])
        tp2_hit = low <= float(trade["tp2"])
        tp3_hit = low <= float(trade["tp3"])
    return sl_hit, tp1_hit, tp2_hit, tp3_hit


async def update_open_trades(context):
    trades = active_trades()
    if not trades:
        return
    try:
        candles = await asyncio.to_thread(yahoo_chart, "5m", "1d")
        candles = only_closed_candles(candles, 5)
        if candles.empty:
            return
        for trade in trades:
            last_checked = trade.get("last_checked")
            if last_checked:
                candles_to_check = candles[candles.index > pd.Timestamp(last_checked)]
            else:
                opened = pd.Timestamp(trade["opened_at"])
                candles_to_check = candles[candles.index >= opened]
            for candle_time, candle in candles_to_check.iterrows():
                sl_hit, tp1_hit, tp2_hit, tp3_hit = hit_levels(trade, candle)

                # If SL and TP are both touched in the same candle, use the conservative
                # assumption: SL first. OHLC data cannot reveal the true intrabar sequence.
                if sl_hit:
                    trade["status"] = "STOP"
                    exit_price = float(trade["sl"])
                    trade["exit"] = exit_price
                    trade["closed_at"] = candle_time.isoformat()
                    trade["result_points"] = points_between(
                        trade["entry"], exit_price
                    ) * (1 if trade["side"] == "BUY" else -1)
                    await notify_trade_close(context, trade, "❌ STOP-LOSS СРАБОТАЛ")
                    break

                if tp1_hit and not trade["tp1_hit"]:
                    trade["tp1_hit"] = True
                    trade["sl"] = trade["entry"]
                    trade["sl_moved_to_be"] = True
                    await notify_tp(context, trade, "TP1", trade["tp1"])

                if tp2_hit and not trade["tp2_hit"]:
                    trade["tp2_hit"] = True
                    await notify_tp(context, trade, "TP2", trade["tp2"])

                if tp3_hit and not trade["tp3_hit"]:
                    trade["tp3_hit"] = True
                    trade["status"] = "TP3"
                    trade["exit"] = trade["tp3"]
                    trade["closed_at"] = candle_time.isoformat()
                    trade["result_points"] = points_between(
                        trade["entry"], trade["exit"]
                    ) * (1 if trade["side"] == "BUY" else -1)
                    await notify_trade_close(context, trade, "🏆 TP3 ДОСТИГНУТ")
                    break

                trade["last_checked"] = candle_time.isoformat()
        save_state()
    except Exception:
        logger.exception("Ошибка сопровождения сделок")


async def notify_tp(context, trade, level):
    flags = [
        f"{'✅' if trade['tp1_hit'] else '⬜'} TP1 {'пройден' if trade['tp1_hit'] else 'ожидается'}",
        f"{'✅' if trade['tp2_hit'] else '⬜'} TP2 {'пройден' if trade['tp2_hit'] else 'ожидается'}",
        f"{'✅' if trade['tp3_hit'] else '⬜'} TP3 {'пройден' if trade['tp3_hit'] else 'ожидается'}",
    ]
    if level == "TP1":
        status = "TP1 ПРОЙДЕН — ЖДЁМ TP2"
        extra = "🛡 Виртуальный SL перенесён на цену входа."
    else:
        status = "TP2 ПРОЙДЕН — ЖДЁМ TP3"
        extra = "Продолжаем сопровождение сделки."
    msg = (
        f"🥇 GOLD AI PRO — SNIPER TRACKER\n"
        f"Сделка #{trade['id']} | {trade['side']}\n"
        f"🎯 {status}\n\n"
        + "\n".join(flags)
        + f"\n\n{extra}\n"
        f"📍 Вход: {fmt_price(trade['entry'])}\n"
        f"📍 Новый SL: {fmt_price(trade['sl'])}\n"
        f"📈 Движение до цели: {abs(points_between(trade['entry'], trade[level.lower()])):.0f} пунктов"
    )
    await context.bot.send_message(chat_id=OWNER_ID, text=msg)


async def notify_trade_close(context, trade, title):
    points = float(trade.get("result_points") or 0)
    pnl = money_pnl(points, trade.get("lot", DEFAULT_LOT))
    msg = (
        f"🥇 GOLD AI PRO — СДЕЛКА ЗАКРЫТА\n"
        f"{title}\n"
        f"Сделка #{trade['id']} | {trade['side']}\n"
        f"Вход: {fmt_price(trade['entry'])}\n"
        f"Выход: {fmt_price(trade['exit'])}\n"
        f"Результат: {points:+.0f} пунктов\n"
        f"Оценка P/L: ${pnl:+.2f} при лоте {trade.get('lot', DEFAULT_LOT):g}\n"
        f"TP1: {'✅' if trade['tp1_hit'] else '⬜'} | "
        f"TP2: {'✅' if trade['tp2_hit'] else '⬜'} | "
        f"TP3: {'✅' if trade['tp3_hit'] else '⬜'}\n"
        f"SL переносился в безубыток: {'ДА' if trade['sl_moved_to_be'] else 'НЕТ'}"
    )
    await context.bot.send_message(chat_id=OWNER_ID, text=msg)


def trade_list_text():
    trades = active_trades()
    if not trades:
        return "📂 Сейчас нет открытых виртуальных сделок."
    lines = ["📂 ОТКРЫТЫЕ СДЕЛКИ"]
    for t in trades:
        lines += [
            "",
            f"#{t['id']} {t['side']} | вход {fmt_price(t['entry'])}",
            f"SL: {fmt_price(t['sl'])} | TP1: {fmt_price(t['tp1'])}",
            f"TP2: {fmt_price(t['tp2'])} | TP3: {fmt_price(t['tp3'])}",
            f"{'✅' if t['tp1_hit'] else '⬜'} TP1  "
            f"{'✅' if t['tp2_hit'] else '⬜'} TP2  "
            f"{'✅' if t['tp3_hit'] else '⬜'} TP3",
            f"SL в безубытке: {'ДА' if t['sl_moved_to_be'] else 'НЕТ'}",
        ]
    return "\n".join(lines)


def history_text():
    closed = [t for t in STATE["trades"] if t.get("status") != "OPEN"]
    if not closed:
        return "📜 История пока пустая."
    lines = ["📜 ПОСЛЕДНИЕ СДЕЛКИ"]
    for t in closed[-10:][::-1]:
        points = float(t.get("result_points") or 0)
        lines.append(
            f"#{t['id']} {t['side']} | {t['status']} | {points:+.0f} пунктов"
        )
    return "\n".join(lines)


def stats_text():
    closed = [t for t in STATE["trades"] if t.get("status") != "OPEN"]
    wins = sum(1 for t in closed if float(t.get("result_points") or 0) > 0)
    losses = sum(1 for t in closed if float(t.get("result_points") or 0) <= 0)
    total_points = sum(float(t.get("result_points") or 0) for t in closed)
    total_money = sum(
        money_pnl(float(t.get("result_points") or 0), t.get("lot", DEFAULT_LOT))
        for t in closed
    )
    return (
        "📊 СТАТИСТИКА GOLD AI PRO\n"
        f"Всего закрыто: {len(closed)}\n"
        f"Прибыльных: {wins}\n"
        f"Убыточных: {losses}\n"
        f"Суммарно: {total_points:+.0f} пунктов\n"
        f"Расчётный P/L: ${total_money:+.2f}\n"
        f"Открыто сейчас: {len(active_trades())}\n\n"
        "Результаты виртуальные и не учитывают комиссии, спред и проскальзывание."
    )


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != OWNER_ID:
        await update.message.reply_text("⛔ Доступ закрыт.")
        return
    await update.message.reply_text(
        "🥇 GOLD AI PRO 7.1 ELITE запущен.\n"
        "Выбери действие в меню.\n\n"
        "Важно: бот анализирует рынок и ведёт виртуальные сделки. "
        "Он не открывает ордера у брокера.",
        reply_markup=keyboard,
    )


async def sniper(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != OWNER_ID:
        return
    await update.message.reply_text("🔎 Проверяю рынок...")
    await send_analysis(update.effective_chat.id, context, create_trade=True)


async def full_analysis(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != OWNER_ID:
        return
    await update.message.reply_text("🔎 Выполняю полный анализ...")
    await send_analysis(update.effective_chat.id, context, create_trade=False)


async def buy_sell(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != OWNER_ID:
        return
    await update.message.reply_text("🔎 Проверяю направление рынка...")
    await send_analysis(update.effective_chat.id, context, create_trade=True)


async def menu_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != OWNER_ID:
        return
    text = (update.message.text or "").strip()
    if text == "🎯 SNIPER":
        await sniper(update, context)
    elif text == "📊 ПОЛНЫЙ АНАЛИЗ":
        await full_analysis(update, context)
    elif text == "📈 BUY / SELL":
        await buy_sell(update, context)
    elif text == "📋 СТАТИСТИКА":
        await update.message.reply_text(stats_text(), reply_markup=keyboard)
    elif text == "📂 ОТКРЫТЫЕ СДЕЛКИ":
        await update.message.reply_text(trade_list_text(), reply_markup=keyboard)
    elif text == "📜 ИСТОРИЯ":
        await update.message.reply_text(history_text(), reply_markup=keyboard)
    elif text == "⚙️ НАСТРОЙКИ":
        await update.message.reply_text(
            f"Инструмент Yahoo: {YAHOO_SYMBOL}\n"
            f"Шаг пункта: {PIP_SIZE:.2f}\n"
            f"Лот для расчёта: {DEFAULT_LOT:g}\n"
            f"Размер контракта: {CONTRACT_SIZE_OZ:g} унций\n"
            f"Макс. возраст котировок: {MAX_DATA_AGE_MINUTES} минут\n\n"
            "GC=F — фьючерс на золото, не точная цена XAUUSD вашего брокера.",
            reply_markup=keyboard,
        )
    elif text == "ℹ️ ПОМОЩЬ":
        await update.message.reply_text(
            "Команды:\n"
            "/start — меню\n"
            "/sniper — анализ и виртуальная сделка при BUY/SELL\n"
            "/analysis — анализ без создания сделки\n"
            "/trades — открытые сделки\n"
            "/stats — статистика\n\n"
            "После TP1 виртуальный SL переносится к цене входа. "
            "Это не меняет стоп-лосс в терминале брокера.",
            reply_markup=keyboard,
        )


async def cmd_trades(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id == OWNER_ID:
        await update.message.reply_text(trade_list_text(), reply_markup=keyboard)


async def cmd_stats(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id == OWNER_ID:
        await update.message.reply_text(stats_text(), reply_markup=keyboard)


async def cmd_analysis(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id == OWNER_ID:
        await update.message.reply_text("🔎 Выполняю анализ...")
        await send_analysis(update.effective_chat.id, context, create_trade=False)


async def cmd_sniper(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id == OWNER_ID:
        await update.message.reply_text("🎯 SNIPER: проверяю рынок...")
        await send_analysis(update.effective_chat.id, context, create_trade=True)


async def auto_signal_job(context: ContextTypes.DEFAULT_TYPE):
    try:
        data = await asyncio.to_thread(analyze_market)
        if data["action"] not in ("BUY", "SELL"):
            logger.info("Автосигнал пропущен: WAIT | age=%.1f", data["age"])
            return
        key = f"{data['action']}:{round(data['price'], 2)}:{data['quote_time']}"
        if key == STATE.get("last_auto_key"):
            return
        STATE["last_auto_key"] = key
        save_state()
        await context.bot.send_message(chat_id=OWNER_ID, text=format_signal(data))
        # Auto alerts are informational; only the SNIPER button/command
        # creates a tracked virtual trade to avoid duplicate trade entries.
    except Exception:
        logger.exception("Ошибка автоматического анализа")


async def tracker_job(context: ContextTypes.DEFAULT_TYPE):
    await update_open_trades(context)


async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE):
    logger.exception("Ошибка Telegram handler", exc_info=context.error)


def main():
    if not BOT_TOKEN:
        raise RuntimeError("Не задан BOT_TOKEN в переменных окружения Render")

    app = Application.builder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("sniper", cmd_sniper))
    app.add_handler(CommandHandler("analysis", cmd_analysis))
    app.add_handler(CommandHandler("trades", cmd_trades))
    app.add_handler(CommandHandler("stats", cmd_stats))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, menu_handler))
    app.add_error_handler(error_handler)

    if app.job_queue:
        app.job_queue.run_repeating(
            auto_signal_job, interval=AUTO_INTERVAL_SECONDS, first=30,
            name="auto_signal"
        )
        app.job_queue.run_repeating(
            tracker_job, interval=TRACK_INTERVAL_SECONDS, first=45,
            name="trade_tracker"
        )

    logger.info(
        "GOLD AI PRO 7.1 ELITE запущен | owner=%s | symbol=%s | pip=%.2f",
        OWNER_ID, YAHOO_SYMBOL, PIP_SIZE
    )
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
