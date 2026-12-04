
import os
import json
import logging
import asyncio
from datetime import datetime, timezone

import requests
import pandas as pd
from openai import OpenAI
from telegram import Update
from telegram.ext import (
    Application,
    CommandHandler,
    ContextTypes
)

# =========================================
# НАСТРОЙКИ
# =========================================

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY", "").strip()
TWELVE_KEY = os.getenv("TWELVE_DATA_API_KEY", "").strip()
CHAT_ID = os.getenv("CHAT_ID", "").strip()

MODEL = os.getenv(
    "OPENAI_MODEL",
    "gpt-6.2-astra"
).strip()

SYMBOL = "XAU/USD"

TIMEFRAMES = {
    "M5": "5min",
    "M15": "15min",
    "H1": "1h",
    "H4": "4h"
}

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s"
)

log = logging.getLogger("GOLD-AI")

http = requests.Session()
ai = None
last_analysis = "Анализ ещё не проводился"


# =========================================
# ПРОВЕРКА НАСТРОЕК
# =========================================

def check_config():

    missing = []

    if not BOT_TOKEN:
        missing.append("BOT_TOKEN")

    if not OPENAI_API_KEY:
        missing.append("OPENAI_API_KEY")

    if not TWELVE_KEY:
        missing.append("TWELVE_DATA_API_KEY")

    if not CHAT_ID:
        missing.append("CHAT_ID")

    if missing:
        raise RuntimeError(
            "Не заданы переменные Render: "
            + ", ".join(missing)
        )

    if not CHAT_ID.lstrip("-").isdigit():
        raise RuntimeError("CHAT_ID должен быть числом")


def allowed(update: Update) -> bool:

    if not update.effective_chat:
        return False

    return str(update.effective_chat.id) == CHAT_ID


# =========================================
# ПОЛУЧЕНИЕ РЫНОЧНЫХ ДАННЫХ
# =========================================

def get_candles(interval):

    url = "https://api.twelvedata.com/time_series"

    params = {
        "symbol": SYMBOL,
        "interval": interval,
        "outputsize": 150,
        "apikey": TWELVE_KEY,
        "timezone": "UTC",
        "format": "JSON"
    }

    response = http.get(
        url,
        params=params,
        timeout=30
    )

    response.raise_for_status()

    data = response.json()

    if "values" not in data:
        raise RuntimeError(
            data.get("message", "Нет рыночных данных")
        )

    df = pd.DataFrame(data["values"])

    for col in ["open", "high", "low", "close"]:
        df[col] = pd.to_numeric(
            df[col],
            errors="coerce"
        )

    df["datetime"] = pd.to_datetime(
        df["datetime"],
        utc=True
    )

    df = (
        df.dropna()
        .sort_values("datetime")
        .reset_index(drop=True)
    )

    if len(df) < 100:
        raise RuntimeError(
            f"Недостаточно свечей для {interval}"
        )

    return df


# =========================================
# ТЕХНИЧЕСКИЕ ИНДИКАТОРЫ
# =========================================

def calculate_indicators(df):

    x = df.copy()

    close = x["close"]

    x["EMA20"] = close.ewm(
        span=20,
        adjust=False
    ).mean()

    x["EMA50"] = close.ewm(
        span=50,
        adjust=False
    ).mean()

    x["EMA200"] = close.ewm(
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

    rs = avg_gain / avg_loss.replace(0, 1e-10)

    x["RSI"] = 100 - (100 / (1 + rs))

    ema12 = close.ewm(
        span=12,
        adjust=False
    ).mean()

    ema26 = close.ewm(
        span=26,
        adjust=False
    ).mean()

    x["MACD"] = ema12 - ema26

    x["MACD_SIGNAL"] = x["MACD"].ewm(
        span=9,
        adjust=False
    ).mean()

    previous_close = close.shift(1)

    tr = pd.concat(
        [
            x["high"] - x["low"],
            (x["high"] - previous_close).abs(),
            (x["low"] - previous_close).abs()
        ],
        axis=1
    ).max(axis=1)

    x["ATR"] = tr.ewm(
        alpha=1 / 14,
        adjust=False
    ).mean()

    return x.dropna().reset_index(drop=True)


# =========================================
# ПОДГОТОВКА ДАННЫХ ДЛЯ AI
# =========================================

def prepare_market_data():

    result = {}

    for name, interval in TIMEFRAMES.items():

        raw = get_candles(interval)
        df = calculate_indicators(raw)

        last = df.iloc[-1]

        recent = df.tail(20)

        candles = []

        for _, row in recent.iterrows():

            candles.append({
                "time": str(row["datetime"]),
                "open": round(float(row["open"]), 2),
                "high": round(float(row["high"]), 2),
                "low": round(float(row["low"]), 2),
                "close": round(float(row["close"]), 2)
            })

        result[name] = {
            "price": round(float(last["close"]), 2),
            "ema20": round(float(last["EMA20"]), 2),
            "ema50": round(float(last["EMA50"]), 2),
            "ema200": round(float(last["EMA200"]), 2),
            "rsi": round(float(last["RSI"]), 2),
            "macd": round(float(last["MACD"]), 4),
            "macd_signal": round(
                float(last["MACD_SIGNAL"]), 4
            ),
            "atr": round(float(last["ATR"]), 2),
            "candles": candles
        }

    return result


# =========================================
# ИСКУССТВЕННЫЙ ИНТЕЛЛЕКТ
# =========================================

def ask_ai(market):

    instructions = """
Ты — GOLD AI, аналитик рынка золота XAU/USD.

Отвечай исключительно на русском языке.

Твоя задача — анализировать предоставленные рыночные
данные и находить качественные торговые ситуации.

Правила:

1. Анализируй H4 и H1 для общего направления.
2. Анализируй M15 для структуры рынка.
3. Анализируй M5 для возможной точки входа.
4. Учитывай EMA20, EMA50, EMA200, RSI, MACD и ATR.
5. Ищи поддержку, сопротивление, пробои и ложные пробои.
6. Не придумывай новости, цены и индикаторы.
7. Не обещай прибыль и не называй сигнал гарантированным.
8. Если данных недостаточно, выбирай WAIT.
9. Если тренды противоречат друг другу, выбирай WAIT.
10. Не предлагай вход без понятного Stop Loss.
11. Не выдумывай точность или процент вероятности.
12. Не используй данные, которых нет во входе.

Если ситуация неясная, лучше пропустить сделку.

Формат ответа:

🎯 GOLD AI — АНАЛИЗ XAU/USD

📊 НАПРАВЛЕНИЕ:
BUY / SELL / WAIT

💰 ТЕКУЩАЯ ЦЕНА:

📈 АНАЛИЗ H4 И H1:

📉 АНАЛИЗ M15:

⚡ СИТУАЦИЯ M5:

🧱 ПОДДЕРЖКА И СОПРОТИВЛЕНИЕ:

🎯 ПЛАН СДЕЛКИ:
Вход:
Stop Loss:
TP1:
TP2:
TP3:

⚖️ РИСК:
Объясни, где идея будет отменена.

🧠 ПОЧЕМУ ТАКОЕ РЕШЕНИЕ:
Объясни простыми словами.

Если входа нет, не указывай выдуманные цены
входа, SL и TP. Напиши WAIT и объясни причину.
"""

    response = ai.responses.create(
        model=MODEL,
        instructions=instructions,
        input=(
            "Проанализируй следующие данные рынка "
            "золота. Это реальные данные котировок, "
            "но они могут иметь задержку.\n\n"
            + json.dumps(
                market,
                ensure_ascii=False
            )
        ),
        max_output_tokens=1400
    )

    answer = response.output_text.strip()

    if not answer:
        raise RuntimeError("AI вернул пустой ответ")

    return answer


# =========================================
# ПОЛНЫЙ АНАЛИЗ
# =========================================

def full_analysis():

    market = prepare_market_data()

    answer = ask_ai(market)

    return answer


# =========================================
# TELEGRAM КОМАНДЫ
# =========================================

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):

    if not allowed(update):
        return

    await update.effective_message.reply_text(
        "🤖 GOLD AI — ТВОЙ ЛИЧНЫЙ AI-ТРЕЙДЕР\n\n"
        "Я анализирую только золото XAU/USD.\n\n"
        "/signal — полный AI-анализ\n"
        "/status — состояние рынка\n"
        "/why — последний анализ\n"
        "/risk — правила управления риском\n"
        "/help — список команд\n\n"
        "Я могу рекомендовать WAIT, когда входа нет."
    )


async def signal(update: Update, context: ContextTypes.DEFAULT_TYPE):

    global last_analysis

    if not allowed(update):
        return

    msg = await update.effective_message.reply_text(
        "🧠 GOLD AI анализирует золото...\n"
        "Проверяю H4, H1, M15 и M5."
    )

    try:

        answer = await asyncio.to_thread(
            full_analysis
        )

        last_analysis = answer

        # Telegram ограничивает длину сообщения.
        for i in range(0, len(answer), 4000):

            await context.bot.send_message(
                chat_id=CHAT_ID,
                text=answer[i:i + 4000]
            )

    except Exception as e:

        log.exception("Ошибка анализа")

        await msg.edit_text(
            "❌ Не удалось выполнить анализ.\n\n"
            + str(e)[:1000]
        )


async def status(update: Update, context: ContextTypes.DEFAULT_TYPE):

    if not allowed(update):
        return

    await update.effective_message.reply_text(
        "🟢 GOLD AI работает.\n"
        "Рынок: XAU/USD\n"
        f"Модель: {MODEL}\n"
        "Автоматическое открытие сделок: выключено.\n\n"
        "Для анализа введи /signal"
    )


async def why(update: Update, context: ContextTypes.DEFAULT_TYPE):

    if not allowed(update):
        return

    await update.effective_message.reply_text(
        last_analysis[:4000]
    )


async def risk(update: Update, context: ContextTypes.DEFAULT_TYPE):

    if not allowed(update):
        return

    await update.effective_message.reply_text(
        "⚖️ ПРАВИЛА РИСКА GOLD AI\n\n"
        "1. Не рискуй всем депозитом.\n"
        "2. Сначала определяй Stop Loss.\n"
        "3. Не увеличивай лот после убытка.\n"
        "4. Не входи без подтверждения.\n"
        "5. Проверяй спред у брокера.\n"
        "6. Сначала тестируй сигналы на демо.\n\n"
        "Бот не открывает сделки и не управляет деньгами."
    )


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE):

    if not allowed(update):
        return

    await update.effective_message.reply_text(
        "📚 КОМАНДЫ GOLD AI\n\n"
        "/start — главное меню\n"
        "/signal — анализ золота\n"
        "/status — состояние бота\n"
        "/why — последний анализ\n"
        "/risk — управление риском\n"
        "/help — помощь"
    )


# =========================================
# ЗАПУСК БОТА
# =========================================

def main():

    global ai

    check_config()

    ai = OpenAI(
        api_key=OPENAI_API_KEY
    )

    app = (
        Application.builder()
        .token(BOT_TOKEN)
        .build()
    )

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("signal", signal))
    app.add_handler(CommandHandler("status", status))
    app.add_handler(CommandHandler("why", why))
    app.add_handler(CommandHandler("risk", risk))
    app.add_handler(CommandHandler("help", help_command))

    log.info("GOLD AI запущен")

    app.run_polling()


if __name__ == "__main__":
    main()
