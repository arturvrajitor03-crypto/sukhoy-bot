
import os
import time
import logging
import threading
import requests
import pandas as pd

from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from telegram import Update, ReplyKeyboardMarkup
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    ContextTypes,
    filters,
)

# ==================================================
# GOLD AI PRO 14.0
# ТОЛЬКО РЕАЛЬНЫЕ ДАННЫЕ MT5
# ==================================================

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()

# MT5 должен передавать данные через доступный HTTP API.
# Не указывай здесь XAUUSDT вместо XAUUSD.s.
MT5_API_URL = os.getenv("MT5_API_URL", "").strip()
MT5_SYMBOL = os.getenv("MT5_SYMBOL", "XAUUSD.s").strip()

SCAN_SECONDS = 300
AUTO_ALERTS = True

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s"
)
log = logging.getLogger("GOLD_AI_14")

session = requests.Session()
session.headers.update({"User-Agent": "GOLD-AI-PRO-14"})


# ==================================================
# HEALTH SERVER
# ==================================================

class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"GOLD AI PRO 14 OK")

    def log_message(self, *args):
        pass


def start_health_server():
    port = int(os.getenv("PORT", "10000"))
    server = ThreadingHTTPServer(
        ("0.0.0.0", port),
        HealthHandler
    )
    threading.Thread(
        target=server.serve_forever,
        daemon=True
    ).start()


# ==================================================
# MT5 DATA
#
# Ожидаемый JSON от твоего MT5-моста:
# {
#   "symbol": "XAUUSD.s",
#   "timeframe": "M5",
#   "candles": [
#     {
#       "time": 1790000000,
#       "open": 4300,
#       "high": 4305,
#       "low": 4298,
#       "close": 4302,
#       "volume": 100
#     }
#   ],
#   "bid": 4301.9,
#   "ask": 4302.1
# }
# ==================================================

def get_mt5_data(timeframe):
    if not MT5_API_URL:
        raise RuntimeError(
            "MT5_API_URL не настроен. "
            "Нужен настоящий источник XAUUSD.s."
        )

    response = session.get(
        MT5_API_URL,
        params={
            "symbol": MT5_SYMBOL,
            "timeframe": timeframe,
            "limit": 300
        },
        timeout=15
    )
    response.raise_for_status()

    data = response.json()

    if data.get("symbol") != MT5_SYMBOL:
        raise RuntimeError(
            "MT5 вернул другой инструмент: "
            + str(data.get("symbol"))
        )

    candles = data.get("candles", [])

    if len(candles) < 210:
        raise RuntimeError(
            f"Недостаточно свечей {timeframe}: {len(candles)}"
        )

    df = pd.DataFrame(candles)

    required = [
        "time", "open", "high",
        "low", "close", "volume"
    ]

    for col in required:
        if col not in df.columns:
            raise RuntimeError(
                f"Нет поля {col} в свечах {timeframe}"
            )

        df[col] = pd.to_numeric(
            df[col],
            errors="coerce"
        )

    df = df.dropna().sort_values("time")
    df = df.drop_duplicates("time")
    df = df.reset_index(drop=True)

    # Последняя свеча ещё может быть открыта.
    df = df.iloc[:-1].copy()

    if len(df) < 200:
        raise RuntimeError("Недостаточно закрытых свечей")

    last_timestamp = float(df.iloc[-1]["time"])

    # Время может приходить в секундах или миллисекундах.
    if last_timestamp > 100000000000:
        last_timestamp /= 1000

    age = time.time() - last_timestamp

    interval_seconds = {
        "M5": 300,
        "M15": 900,
        "H1": 3600,
        "H4": 14400
    }[timeframe]

    if age < -60:
        raise RuntimeError("Время свечи из будущего")

    if age > interval_seconds * 2:
        raise RuntimeError(
            f"Устаревшие свечи {timeframe}: "
            f"{int(age)} секунд"
        )

    return df


def get_live_price():
    if not MT5_API_URL:
        raise RuntimeError("Нет подключения MT5")

    response = session.get(
        MT5_API_URL,
        params={
            "symbol": MT5_SYMBOL,
            "timeframe": "M5",
            "limit": 3
        },
        timeout=15
    )
    response.raise_for_status()

    data = response.json()

    if data.get("symbol") != MT5_SYMBOL:
        raise RuntimeError("Неверный символ котировки")

    bid = float(data.get("bid", 0))
    ask = float(data.get("ask", 0))

    if bid <= 0 or ask <= 0 or ask < bid:
        raise RuntimeError("Некорректные Bid/Ask")

    received = time.time()
    server_time = float(data.get("server_time", 0))

    if server_time > 100000000000:
        server_time /= 1000

    if server_time <= 0:
        raise RuntimeError("Нет времени котировки MT5")

    if received - server_time > 30:
        raise RuntimeError("Котировка MT5 устарела")

    return (bid + ask) / 2


# ==================================================
# INDICATORS
# ==================================================

def indicators(df):
    df = df.copy()

    close = df["close"]
    high = df["high"]
    low = df["low"]

    df["ema20"] = close.ewm(
        span=20,
        adjust=False
    ).mean()

    df["ema50"] = close.ewm(
        span=50,
        adjust=False
    ).mean()

    df["ema200"] = close.ewm(
        span=200,
        adjust=False
    ).mean()

    delta = close.diff()

    gain = delta.clip(lower=0)
    loss = -delta.clip(upper=0)

    avg_gain = gain.ewm(
        alpha=1 / 14,
        adjust=False
    ).mean()

    avg_loss = loss.ewm(
        alpha=1 / 14,
        adjust=False
    ).mean()

    rs = avg_gain / avg_loss.replace(0, 0.000001)

    df["rsi"] = 100 - 100 / (1 + rs)

    previous = close.shift(1)

    tr = pd.concat(
        [
            high - low,
            (high - previous).abs(),
            (low - previous).abs()
        ],
        axis=1
    ).max(axis=1)

    df["atr"] = tr.ewm(
        alpha=1 / 14,
        adjust=False
    ).mean()

    ema12 = close.ewm(
        span=12,
        adjust=False
    ).mean()

    ema26 = close.ewm(
        span=26,
        adjust=False
    ).mean()

    df["macd"] = ema12 - ema26

    df["macd_signal"] = df["macd"].ewm(
        span=9,
        adjust=False
    ).mean()

    return df.dropna().reset_index(drop=True)


# ==================================================
# TIMEFRAME ANALYSIS
# ==================================================

def analyze_tf(name):
    raw = get_mt5_data(name)
    df = indicators(raw)

    last = df.iloc[-1]

    score = 0
    reasons = []

    if last["ema20"] > last["ema50"]:
        score += 1
        reasons.append("EMA20 выше EMA50")
    else:
        score -= 1
        reasons.append("EMA20 ниже EMA50")

    if last["close"] > last["ema200"]:
        score += 1
        reasons.append("Цена выше EMA200")
    else:
        score -= 1
        reasons.append("Цена ниже EMA200")

    if last["macd"] > last["macd_signal"]:
        score += 1
        reasons.append("MACD вверх")
    else:
        score -= 1
        reasons.append("MACD вниз")

    if last["rsi"] > 55:
        score += 1
        reasons.append("RSI покупателей")
    elif last["rsi"] < 45:
        score -= 1
        reasons.append("RSI продавцов")

    return {
        "score": score,
        "close": float(last["close"]),
        "rsi": float(last["rsi"]),
        "atr": float(last["atr"]),
        "high": float(last["high"]),
        "low": float(last["low"]),
        "reasons": reasons
    }


# ==================================================
# MARKET ANALYSIS
# ==================================================

def analyze_market():
    price = get_live_price()

    names = ["M5", "M15", "H1", "H4"]

    results = {}

    for name in names:
        results[name] = analyze_tf(name)

    total = sum(
        item["score"]
        for item in results.values()
    )

    bullish = sum(
        1 for item in results.values()
        if item["score"] > 0
    )

    bearish = sum(
        1 for item in results.values()
        if item["score"] < 0
    )

    signal = "WAIT"
    strength = 0
    reason = "Нет достаточного подтверждения"

    if total >= 9 and bullish >= 3:
        signal = "BUY"
        strength = min(95, 65 + total * 3)
        reason = "Подтверждение покупателей"

    elif total <= -9 and bearish >= 3:
        signal = "SELL"
        strength = min(95, 65 + abs(total) * 3)
        reason = "Подтверждение продавцов"

    atr = results["M15"]["atr"]

    # Дополнительная проверка разброса цены.
    if signal == "BUY":
        entry = price
        sl = price - atr * 1.5
        tp1 = price + atr
        tp2 = price + atr * 2
        tp3 = price + atr * 3

    elif signal == "SELL":
        entry = price
        sl = price + atr * 1.5
        tp1 = price - atr
        tp2 = price - atr * 2
        tp3 = price - atr * 3

    else:
        entry = sl = tp1 = tp2 = tp3 = None

    m5 = results["M5"]

    impulse = "НЕТ"
    impulse_strength = 0

    if m5["atr"] > 0:
        candle_move = abs(
            m5["close"] - m5["low"]
        )

        if candle_move > m5["atr"] * 1.2:
            impulse = (
                "ВВЕРХ"
                if m5["close"] > m5["low"] + m5["atr"] * 0.6
                else "ВНИЗ"
            )

            impulse_strength = 70

    h1 = results["H1"]

    reversal = "Нет подтверждения разворота"

    if h1["score"] > 0 and results["M15"]["score"] < 0:
        reversal = "Краткосрочное давление вниз"

    elif h1["score"] < 0 and results["M15"]["score"] > 0:
        reversal = "Краткосрочное давление вверх"

    return {
        "symbol": MT5_SYMBOL,
        "price": price,
        "signal": signal,
        "strength": strength,
        "reason": reason,
        "entry": entry,
        "sl": sl,
        "tp1": tp1,
        "tp2": tp2,
        "tp3": tp3,
        "results": results,
        "impulse": impulse,
        "impulse_strength": impulse_strength,
        "reversal": reversal
    }


# ==================================================
# FORMAT
# ==================================================

def format_signal(data):
    labels = {
        "BUY": "🟢 BUY — ПОКУПКА",
        "SELL": "🔴 SELL — ПРОДАЖА",
        "WAIT": "🟡 WAIT — ОЖИДАНИЕ"
    }

    text = (
        "🥇 GOLD AI PRO 14.0\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"{labels[data['signal']]}\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"Инструмент: {data['symbol']}\n"
        f"Цена MT5: {data['price']:.2f}\n"
        f"Сила: {data['strength']}%\n"
        f"Причина: {data['reason']}\n\n"
    )

    if data["entry"] is not None:
        text += (
            f"🎯 Entry: {data['entry']:.2f}\n"
            f"🛑 SL: {data['sl']:.2f}\n"
            f"✅ TP1: {data['tp1']:.2f}\n"
            f"✅ TP2: {data['tp2']:.2f}\n"
            f"✅ TP3: {data['tp3']:.2f}\n\n"
        )
    else:
        text += "Нет подтверждённой точки входа.\n\n"

    text += (
        f"⚡ Импульс: {data['impulse']}\n"
        f"Сила импульса: {data['impulse_strength']}%\n"
        f"🔄 {data['reversal']}\n\n"
        "ТАЙМФРЕЙМЫ:\n"
    )

    for name, item in data["results"].items():
        direction = (
            "ВВЕРХ" if item["score"] > 0
            else "ВНИЗ" if item["score"] < 0
            else "НЕЙТРАЛЬНО"
        )

        text += (
            f"{name}: {direction} | RSI {item['rsi']:.1f}\n"
        )

    text += (
        "\n⚠️ Анализ не гарантирует прибыль. "
        "Проверяй сначала на демо."
    )

    return text


# ==================================================
# NEWS
# ==================================================

def news_text():
    return (
        "📰 НОВОСТИ\n\n"
        "В этой версии новостной источник ещё не подключён.\n"
        "Не буду придумывать новости или их влияние."
    )


# ==================================================
# TELEGRAM BUTTONS
# ==================================================

KEYBOARD = ReplyKeyboardMarkup(
    [
        ["📊 СИГНАЛ", "⚡ ИМПУЛЬС"],
        ["📰 НОВОСТИ", "🔄 РАЗВОРОТ"],
        ["💰 ЦЕНА", "ℹ️ СТАТУС"]
    ],
    resize_keyboard=True
)


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chats = context.application.bot_data.setdefault(
        "chats", set()
    )

    chats.add(update.effective_chat.id)

    await update.message.reply_text(
        "🥇 GOLD AI PRO 14.0\n\n"
        "Анализ XAUUSD.s через MT5.\n"
        "Если нет свежей котировки — WAIT.\n"
        "Нажми кнопку СИГНАЛ.",
        reply_markup=KEYBOARD
    )


async def signal_command(update, context):
    try:
        data = analyze_market()

        await update.message.reply_text(
            format_signal(data),
            reply_markup=KEYBOARD
        )

    except Exception as e:
        log.exception("Signal error")

        await update.message.reply_text(
            "🟡 WAIT — НЕТ НАДЁЖНЫХ ДАННЫХ\n\n"
            f"Причина: {str(e)[:800]}",
            reply_markup=KEYBOARD
        )


async def price_command(update, context):
    try:
        price = get_live_price()

        await update.message.reply_text(
            f"💰 {MT5_SYMBOL}\n"
            f"Цена MT5: {price:.2f}",
            reply_markup=KEYBOARD
        )

    except Exception as e:
        await update.message.reply_text(
            f"Нет свежей цены:\n{str(e)[:800]}",
            reply_markup=KEYBOARD
        )


async def impulse_command(update, context):
    try:
        data = analyze_market()

        await update.message.reply_text(
            f"⚡ ИМПУЛЬС {MT5_SYMBOL}\n\n"
            f"Направление: {data['impulse']}\n"
            f"Сила: {data['impulse_strength']}%\n"
            f"Цена: {data['price']:.2f}",
            reply_markup=KEYBOARD
        )

    except Exception as e:
        await update.message.reply_text(
            f"Нет данных: {str(e)[:800]}",
            reply_markup=KEYBOARD
        )


async def reversal_command(update, context):
    try:
        data = analyze_market()

        await update.message.reply_text(
            f"🔄 РАЗВОРОТ\n\n"
            f"{data['reversal']}\n"
            f"Цена: {data['price']:.2f}\n"
            f"Сигнал: {data['signal']}",
            reply_markup=KEYBOARD
        )

    except Exception as e:
        await update.message.reply_text(
            f"Нет данных: {str(e)[:800]}",
            reply_markup=KEYBOARD
        )


async def news_command(update, context):
    await update.message.reply_text(
        news_text(),
        reply_markup=KEYBOARD
    )


async def status_command(update, context):
    await update.message.reply_text(
        "🥇 GOLD AI PRO 14.0\n"
        f"Инструмент: {MT5_SYMBOL}\n"
        "Источник: MT5 API\n"
        f"Интервал проверки: {SCAN_SECONDS} сек.\n"
        "Автоторговля: выключена\n"
        "Сигналы: только при наличии свежих данных",
        reply_markup=KEYBOARD
    )


async def buttons(update, context):
    value = update.message.text

    actions = {
        "📊 СИГНАЛ": signal_command,
        "⚡ ИМПУЛЬС": impulse_command,
        "📰 НОВОСТИ": news_command,
        "🔄 РАЗВОРОТ": reversal_command,
        "💰 ЦЕНА": price_command,
        "ℹ️ СТАТУС": status_command
    }

    action = actions.get(value)

    if action:
        await action(update, context)


# ==================================================
# AUTOMATIC ALERTS
# ==================================================

async def automatic_scan(context: ContextTypes.DEFAULT_TYPE):
    chats = context.application.bot_data.get(
        "chats", set()
    )

    if not AUTO_ALERTS or not chats:
        return

    try:
        data = analyze_market()

        if data["signal"] == "WAIT":
            return

        if data["strength"] < 80:
            return

        key = (
            data["signal"],
            round(data["price"], 1)
        )

        previous = context.application.bot_data.get(
            "last_alert"
        )

        if previous == key:
            return

        context.application.bot_data["last_alert"] = key

        message = format_signal(data)

        for chat_id in list(chats):
            try:
                await context.bot.send_message(
                    chat_id=chat_id,
                    text=message
                )
            except Exception:
                log.exception("Send error")

    except Exception:
        log.exception("Automatic scan failed")


# ==================================================
# MAIN
# ==================================================

def main():
    if not BOT_TOKEN:
        raise RuntimeError(
            "Не задан BOT_TOKEN в Render Environment"
        )

    start_health_server()

    app = (
        Application.builder()
        .token(BOT_TOKEN)
        .build()
    )

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("signal", signal_command))
    app.add_handler(CommandHandler("price", price_command))
    app.add_handler(CommandHandler("impulse", impulse_command))
    app.add_handler(CommandHandler("reversal", reversal_command))
    app.add_handler(CommandHandler("news", news_command))
    app.add_handler(CommandHandler("status", status_command))

    app.add_handler(
        MessageHandler(
            filters.TEXT & ~filters.COMMAND,
            buttons
        )
    )

    app.job_queue.run_repeating(
        automatic_scan,
        interval=SCAN_SECONDS,
        first=30
    )

    log.info("GOLD AI PRO 14.0 STARTED")

    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
