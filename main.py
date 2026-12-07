
import os
import time
import asyncio
import logging
from datetime import datetime, timezone

import requests
from telegram import Update, ReplyKeyboardMarkup
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    ContextTypes,
    filters,
)

# =====================================================
# GOLD AI PRO 8.2 ELITE
# =====================================================

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()

SYMBOL = "GC=F"
SCAN_SECONDS = 300

logging.basicConfig(
    format="%(asctime)s | %(levelname)s | %(message)s",
    level=logging.INFO
)

log = logging.getLogger("GOLD_AI_PRO")

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120 Safari/537.36"
}

SESSION = requests.Session()
SESSION.headers.update(HEADERS)

TIMEFRAMES = {
    "M5": {"interval": "5m", "range": "5d", "max_age": 25 * 60},
    "M15": {"interval": "15m", "range": "1mo", "max_age": 40 * 60},
    "H1": {"interval": "60m", "range": "3mo", "max_age": 100 * 60},
}

KEYBOARD = ReplyKeyboardMarkup(
    [
        ["📊 СИГНАЛ", "🔄 ПРОВЕРИТЬ"],
        ["ℹ️ СТАТУС"]
    ],
    resize_keyboard=True
)


# =====================================================
# YAHOO FINANCE DATA
# =====================================================

def get_candles(interval, period):
    url = "https://query1.finance.yahoo.com/v8/finance/chart/GC%3DF"

    params = {
        "interval": interval,
        "range": period,
        "includePrePost": "false",
        "events": "history"
    }

    errors = []

    for host in [
        "query1.finance.yahoo.com",
        "query2.finance.yahoo.com"
    ]:
        try:
            url = f"https://{host}/v8/finance/chart/GC%3DF"

            response = SESSION.get(
                url,
                params=params,
                timeout=20
            )

            response.raise_for_status()
            data = response.json()

            result = data.get("chart", {}).get("result")

            if not result:
                raise ValueError(
                    str(data.get("chart", {}).get("error"))
                )

            item = result[0]

            timestamps = item.get("timestamp", [])
            quote = item["indicators"]["quote"][0]

            closes = quote.get("close", [])
            highs = quote.get("high", [])
            lows = quote.get("low", [])

            candles = []

            for i, ts in enumerate(timestamps):
                if (
                    i >= len(closes)
                    or closes[i] is None
                    or highs[i] is None
                    or lows[i] is None
                ):
                    continue

                candles.append({
                    "time": int(ts),
                    "close": float(closes[i]),
                    "high": float(highs[i]),
                    "low": float(lows[i])
                })

            if len(candles) < 200:
                raise ValueError(
                    f"Недостаточно свечей: {len(candles)}"
                )

            return candles

        except Exception as e:
            errors.append(f"{host}: {str(e)[:180]}")

    raise RuntimeError(" | ".join(errors))


# =====================================================
# INDICATORS
# =====================================================

def ema(values, period):
    alpha = 2 / (period + 1)
    result = [values[0]]

    for value in values[1:]:
        result.append(
            alpha * value + (1 - alpha) * result[-1]
        )

    return result


def rsi(values, period=14):
    gains = []
    losses = []

    for i in range(1, len(values)):
        change = values[i] - values[i - 1]
        gains.append(max(change, 0))
        losses.append(max(-change, 0))

    avg_gain = sum(gains[-period:]) / period
    avg_loss = sum(losses[-period:]) / period

    if avg_loss == 0:
        return 100.0

    rs = avg_gain / avg_loss
    return 100 - (100 / (1 + rs))


def calculate_atr(candles, period=14):
    ranges = []

    for i in range(1, len(candles)):
        current = candles[i]
        previous = candles[i - 1]

        tr = max(
            current["high"] - current["low"],
            abs(current["high"] - previous["close"]),
            abs(current["low"] - previous["close"])
        )

        ranges.append(tr)

    return sum(ranges[-period:]) / period


def macd(values):
    fast = ema(values, 12)
    slow = ema(values, 26)

    line = [
        fast[i] - slow[i]
        for i in range(len(values))
    ]

    signal = ema(line, 9)

    return line[-1], signal[-1]


# =====================================================
# TIMEFRAME ANALYSIS
# =====================================================

def analyze_timeframe(candles):
    closes = [c["close"] for c in candles]

    current = closes[-1]

    ema20 = ema(closes, 20)[-1]
    ema50 = ema(closes, 50)[-1]
    ema200 = ema(closes, 200)[-1]

    rsi_value = rsi(closes)
    macd_value, macd_signal = macd(closes)

    score = 0

    if current > ema20:
        score += 1
    elif current < ema20:
        score -= 1

    if ema20 > ema50:
        score += 1
    elif ema20 < ema50:
        score -= 1

    if ema50 > ema200:
        score += 1
    elif ema50 < ema200:
        score -= 1

    if macd_value > macd_signal:
        score += 1
    elif macd_value < macd_signal:
        score -= 1

    if 52 <= rsi_value <= 72:
        score += 1
    elif 28 <= rsi_value <= 48:
        score -= 1

    return {
        "price": current,
        "ema20": ema20,
        "ema50": ema50,
        "ema200": ema200,
        "rsi": rsi_value,
        "macd": macd_value,
        "macd_signal": macd_signal,
        "atr": calculate_atr(candles),
        "score": score,
        "timestamp": candles[-1]["time"]
    }


# =====================================================
# MAIN SIGNAL ENGINE
# =====================================================

def analyze_market():

    try:
        data = {}

        for name, settings in TIMEFRAMES.items():

            candles = get_candles(
                settings["interval"],
                settings["range"]
            )

            result = analyze_timeframe(candles)

            age = time.time() - result["timestamp"]

            if age < -120:
                raise ValueError(
                    f"{name}: некорректное время свечи"
                )

            if age > settings["max_age"]:
                raise ValueError(
                    f"{name}: устаревшие данные "
                    f"({age / 60:.1f} минут)"
                )

            result["age"] = age
            data[name] = result

        m5 = data["M5"]
        m15 = data["M15"]
        h1 = data["H1"]

        total_score = (
            m5["score"]
            + m15["score"] * 2
            + h1["score"] * 2
        )

        direction = "WAIT"

        if (
            total_score >= 7
            and m15["score"] >= 3
            and h1["score"] >= 2
        ):
            direction = "BUY"

        elif (
            total_score <= -7
            and m15["score"] <= -3
            and h1["score"] <= -2
        ):
            direction = "SELL"

        entry = m5["price"]

        # ATR from M15 for risk calculation
        atr = m15["atr"]

        sl = None
        tp1 = None
        tp2 = None
        tp3 = None

        if direction == "BUY":
            sl = entry - atr * 1.5
            risk = entry - sl
            tp1 = entry + risk
            tp2 = entry + risk * 2
            tp3 = entry + risk * 3

        elif direction == "SELL":
            sl = entry + atr * 1.5
            risk = sl - entry
            tp1 = entry - risk
            tp2 = entry - risk * 2
            tp3 = entry - risk * 3

        confidence = min(
            100,
            int(abs(total_score) / 25 * 100)
        )

        return {
            "direction": direction,
            "price": entry,
            "sl": sl,
            "tp1": tp1,
            "tp2": tp2,
            "tp3": tp3,
            "atr": atr,
            "confidence": confidence,
            "score": total_score,
            "data": data,
            "error": None
        }

    except Exception as e:
        log.exception("Market analysis error")

        return {
            "direction": "WAIT",
            "error": str(e)
        }


# =====================================================
# MESSAGE FORMAT
# =====================================================

def format_signal(result):

    if result.get("error"):
        return (
            "🟡 GOLD AI PRO 8.2 — WAIT\n"
            "━━━━━━━━━━━━━━━━━━\n"
            "❌ НЕТ СВЕЖИХ НАДЁЖНЫХ ДАННЫХ\n\n"
            f"ПРИЧИНА: {result['error']}\n\n"
            "Бот не использует старую цену.\n"
            "Сигнал не выдаётся."
        )

    direction = result["direction"]

    if direction == "BUY":
        title = "🟢 BUY — ПОКУПКА"

    elif direction == "SELL":
        title = "🔴 SELL — ПРОДАЖА"

    else:
        title = "🟡 WAIT — ОЖИДАНИЕ"

    lines = [
        "🥇 GOLD AI PRO 8.2 ELITE",
        "━━━━━━━━━━━━━━━━━━",
        title,
        "━━━━━━━━━━━━━━━━━━",
        f"💰 Цена: {result['price']:.2f}",
        f"🎯 Техническое совпадение: {result['confidence']}/100",
        f"📊 Баллы анализа: {result['score']}",
        f"📏 ATR M15: {result['atr']:.2f}",
        "━━━━━━━━━━━━━━━━━━",
        "📡 АНАЛИЗ ТАЙМФРЕЙМОВ"
    ]

    for name in ["M5", "M15", "H1"]:
        item = result["data"][name]

        lines.append(
            f"{name}: RSI {item['rsi']:.1f} | "
            f"EMA20 {item['ema20']:.2f} | "
            f"Баллы {item['score']:+d}"
        )

    lines.append("━━━━━━━━━━━━━━━━━━")

    if direction != "WAIT":

        lines.extend([
            "🎯 ТОРГОВЫЙ ПЛАН",
            f"🟢 ENTRY: {result['price']:.2f}",
            f"🛑 STOP LOSS: {result['sl']:.2f}",
            f"🥇 TAKE PROFIT 1: {result['tp1']:.2f}",
            f"🥈 TAKE PROFIT 2: {result['tp2']:.2f}",
            f"🥉 TAKE PROFIT 3: {result['tp3']:.2f}",
            "━━━━━━━━━━━━━━━━━━"
        ])

    else:
        lines.append(
            "⚠️ Нет достаточного подтверждения "
            "для входа.\nНе открывать сделку только "
            "по одному индикатору."
        )

    lines.extend([
        "",
        "📡 Источник: Yahoo Finance GC=F",
        "⏱ Проверка свежести: включена",
        "⚠️ GC=F — фьючерс золота, не спотовый XAUUSD.",
        "⚠️ Анализ не гарантирует прибыль."
    ])

    return "\n".join(lines)


# =====================================================
# TELEGRAM COMMANDS
# =====================================================

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):

    chat_id = update.effective_chat.id

    context.application.bot_data.setdefault(
        "subscribers", set()
    ).add(chat_id)

    await update.message.reply_text(
        "🥇 GOLD AI PRO 8.2 ELITE\n\n"
        "✅ Бот подключён.\n"
        "✅ Источник: Yahoo Finance.\n"
        "✅ Bybit отключён.\n"
        "✅ Автоматический мониторинг включён.\n\n"
        "Нажми 📊 СИГНАЛ для анализа золота.",
        reply_markup=KEYBOARD
    )

    await send_signal(update, context)


async def send_signal(update, context):

    await update.message.reply_text(
        "🔎 Проверяю рынок золота...\n"
        "Анализирую M5 / M15 / H1."
    )

    result = await asyncio.to_thread(analyze_market)

    await update.message.reply_text(
        format_signal(result),
        reply_markup=KEYBOARD
    )


async def signal_command(update, context):
    await send_signal(update, context)


async def status_command(update, context):

    await update.message.reply_text(
        "🥇 GOLD AI PRO 8.2 ELITE\n\n"
        "Источник: Yahoo Finance GC=F\n"
        "Bybit: отключён\n"
        "M5 / M15 / H1: включены\n"
        "Автопроверка: каждые 5 минут\n"
        "Новости: не отправляются\n"
        "Старые данные: запрещены\n"
        "Режим: BUY / SELL / WAIT",
        reply_markup=KEYBOARD
    )


async def text_handler(update, context):

    message = update.message.text

    if message in ["📊 СИГНАЛ", "🔄 ПРОВЕРИТЬ"]:
        await send_signal(update, context)

    elif message == "ℹ️ СТАТУС":
        await status_command(update, context)


# =====================================================
# AUTOMATIC MONITORING
# =====================================================

async def auto_scan(context: ContextTypes.DEFAULT_TYPE):

    subscribers = context.application.bot_data.get(
        "subscribers", set()
    )

    if not subscribers:
        return

    result = await asyncio.to_thread(analyze_market)

    direction = result.get("direction", "WAIT")

    # Automatic notifications only for BUY or SELL
    if direction not in ["BUY", "SELL"]:
        return

    signature = (
        direction,
        round(result["price"], 1)
    )

    last_alert = context.application.bot_data.get(
        "last_alert"
    )

    if signature == last_alert:
        return

    context.application.bot_data["last_alert"] = signature

    message = format_signal(result)

    for chat_id in list(subscribers):

        try:
            await context.bot.send_message(
                chat_id=chat_id,
                text=message
            )

        except Exception:
            log.exception(
                "Telegram send error: %s",
                chat_id
            )


# =====================================================
# START APPLICATION
# =====================================================

def main():

    if not BOT_TOKEN:
        raise RuntimeError(
            "BOT_TOKEN не установлен в Render Environment"
        )

    app = Application.builder().token(BOT_TOKEN).build()

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("signal", signal_command))
    app.add_handler(CommandHandler("status", status_command))

    app.add_handler(
        MessageHandler(
            filters.TEXT & ~filters.COMMAND,
            text_handler
        )
    )

    app.job_queue.run_repeating(
        auto_scan,
        interval=SCAN_SECONDS,
        first=30
    )

    log.info("GOLD AI PRO 8.2 ELITE STARTED")
    log.info("Symbol: %s", SYMBOL)
    log.info("Source: Yahoo Finance")
    log.info("Scan: %s seconds", SCAN_SECONDS)

    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
