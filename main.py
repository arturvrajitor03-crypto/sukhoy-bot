
import os
import json
import time
import logging
import asyncio
import threading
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
    "gpt-4.1-mini"
).strip()

SYMBOL = "XAU/USD"
OUTPUT_SIZE = 300
CACHE_SECONDS = 60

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

# Кэш котировок
market_cache = {}
cache_lock = threading.Lock()
analysis_lock = threading.Lock()


class MarketDataError(Exception):
    pass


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


def allowed(update: Update):

    if not update.effective_chat:
        return False

    return str(update.effective_chat.id) == CHAT_ID


# =========================================
# ПОЛУЧЕНИЕ СВЕЧЕЙ
# =========================================

def get_candles(interval):

    now = time.monotonic()

    # Проверяем кэш
    with cache_lock:

        cached = market_cache.get(interval)

        if cached:
            data, saved_time = cached

            if now - saved_time < CACHE_SECONDS:
                log.info(
                    "Используем кэш для %s",
                    interval
                )
                return data.copy()

    url = "https://api.twelvedata.com/time_series"

    params = {
        "symbol": SYMBOL,
        "interval": interval,
        "outputsize": OUTPUT_SIZE,
        "apikey": TWELVE_KEY,
        "timezone": "UTC",
        "format": "JSON"
    }

    data = None

    for attempt in range(2):

        try:

            response = http.get(
                url,
                params=params,
                timeout=25
            )

            if response.status_code == 429:

                if attempt == 0:

                    retry_after = response.headers.get(
                        "Retry-After",
                        "15"
                    )

                    try:
                        wait = min(
                            max(int(retry_after), 1),
                            60
                        )
                    except ValueError:
                        wait = 15

                    log.warning(
                        "Twelve Data ограничил запросы. "
                        "Повтор через %s секунд",
                        wait
                    )

                    time.sleep(wait)
                    continue

                raise MarketDataError(
                    "Twelve Data: превышен лимит запросов "
                    "(429). Проверь лимит API."
                )

            response.raise_for_status()

            data = response.json()

            if "values" not in data:

                message = data.get(
                    "message",
                    "Нет рыночных данных"
                )

                raise MarketDataError(
                    "Twelve Data: " + str(message)
                )

            break

        except requests.exceptions.Timeout:

            raise MarketDataError(
                "Превышено время ожидания Twelve Data."
            )

        except requests.exceptions.HTTPError as e:

            raise MarketDataError(
                "Ошибка HTTP Twelve Data: "
                + str(e.response.status_code)
            )

        except requests.exceptions.RequestException:

            raise MarketDataError(
                "Не удалось подключиться к Twelve Data."
            )

    if not data or "values" not in data:

        raise MarketDataError(
            "Не удалось получить свечи."
        )

    df = pd.DataFrame(data["values"])

    required = [
        "datetime",
        "open",
        "high",
        "low",
        "close"
    ]

    if not all(col in df.columns for col in required):
        raise MarketDataError(
            "В ответе отсутствуют необходимые данные."
        )

    for col in ["open", "high", "low", "close"]:

        df[col] = pd.to_numeric(
            df[col],
            errors="coerce"
        )

    df["datetime"] = pd.to_datetime(
        df["datetime"],
        utc=True,
        errors="coerce"
    )

    df = (
        df.dropna(subset=required)
        .sort_values("datetime")
        .reset_index(drop=True)
    )

    if len(df) < 220:

        raise MarketDataError(
            f"Недостаточно свечей для {interval}: "
            f"{len(df)}. Нужно минимум 220."
        )

    # Сохраняем кэш
    with cache_lock:

        market_cache[interval] = (
            df.copy(),
            time.monotonic()
        )

    log.info(
        "Получено %s свечей для %s",
        len(df),
        interval
    )

    return df


# =========================================
# ИНДИКАТОРЫ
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

    x["RSI"] = 100 - (
        100 / (1 + rs)
    )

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
# ПОДГОТОВКА РЫНКА
# =========================================

def prepare_market_data():

    result = {}

    for name, interval in TIMEFRAMES.items():

        log.info("Анализ таймфрейма %s", name)

        raw = get_candles(interval)

        df = calculate_indicators(raw)

        last = df.iloc[-1]

        recent = df.tail(20)

        candles = []

        for _, row in recent.iterrows():

            candles.append({

                "time": str(row["datetime"]),

                "open": round(
                    float(row["open"]), 2
                ),

                "high": round(
                    float(row["high"]), 2
                ),

                "low": round(
                    float(row["low"]), 2
                ),

                "close": round(
                    float(row["close"]), 2
                )

            })

        result[name] = {

            "price": round(
                float(last["close"]), 2
            ),

            "ema20": round(
                float(last["EMA20"]), 2
            ),

            "ema50": round(
                float(last["EMA50"]), 2
            ),

            "ema200": round(
                float(last["EMA200"]), 2
            ),

            "rsi": round(
                float(last["RSI"]), 2
            ),

            "macd": round(
                float(last["MACD"]), 4
            ),

            "macd_signal": round(
                float(last["MACD_SIGNAL"]), 4
            ),

            "atr": round(
                float(last["ATR"]), 2
            ),

            "candles": candles

        }

    return result


# =========================================
# GOLD AI
# =========================================

def ask_ai(market):

    instructions = """
Ты — GOLD AI, профессиональный аналитик XAU/USD.

Отвечай только на русском языке.

АНАЛИЗИРУЙ:

1. H4 — глобальное направление.
2. H1 — подтверждение тренда.
3. M15 — структура рынка.
4. M5 — точка входа.

ИНДИКАТОРЫ:

EMA20
EMA50
EMA200
RSI
MACD
ATR

ИЩИ:

- Поддержку и сопротивление.
- Пробои уровней.
- Ложные пробои.
- Разворотные модели.
- Сильные импульсы.
- Откаты.
- Подтверждение BUY и SELL.

ПРАВИЛА:

1. Не выдумывай цены.
2. Не выдумывай новости.
3. Не придумывай вероятность прибыли.
4. Не обещай гарантированный результат.
5. Если сигнала нет — WAIT.
6. Не открывай сделку против сильного тренда
   без подтверждённого разворота.
7. Учитывай ATR при определении Stop Loss.
8. Не используй незакрытые свечи как подтверждённые.
9. Все цены должны соответствовать данным рынка.
10. Если данные противоречивы — WAIT.

ФОРМАТ:

🎯 GOLD AI — XAU/USD

📊 НАПРАВЛЕНИЕ:
BUY / SELL / WAIT

💰 ТЕКУЩАЯ ЦЕНА:

📈 H4 И H1:

📉 M15:

⚡ M5:

🧱 ПОДДЕРЖКА:

🧱 СОПРОТИВЛЕНИЕ:

🎯 ПЛАН СДЕЛКИ:

Вход:
Stop Loss:
TP1:
TP2:
TP3:

⚖️ РИСК:

🧠 ПОЧЕМУ ЭТОТ СИГНАЛ:

Если вход не подтверждён, укажи WAIT.
Не придумывай вход, SL и TP.
"""

    response = ai.responses.create(

        model=MODEL,

        instructions=instructions,

        input=(
            "Проанализируй реальные данные XAU/USD.\n"
            "Учитывай возможную задержку котировок.\n\n"
            + json.dumps(
                market,
                ensure_ascii=False
            )
        ),

        max_output_tokens=1800,

        timeout=90

    )

    answer = response.output_text.strip()

    if not answer:

        raise RuntimeError(
            "AI вернул пустой ответ."
        )

    return answer


# =========================================
# ПОЛНЫЙ АНАЛИЗ
# =========================================

def full_analysis():

    # Не допускаем параллельные анализы
    with analysis_lock:

        market = prepare_market_data()

        answer = ask_ai(market)

        return answer


# =========================================
# START
# =========================================

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):

    if not allowed(update):
        return

    await update.effective_message.reply_text(

        "🤖 GOLD AI — ТВОЙ ЛИЧНЫЙ AI-АНАЛИТИК\n\n"

        "Я анализирую золото XAU/USD.\n\n"

        "/signal — полный анализ\n"
        "/status — состояние бота\n"
        "/why — последний анализ\n"
        "/risk — управление риском\n"
        "/help — помощь\n\n"

        "Если ситуация неясная, я выбираю WAIT."

    )


# =========================================
# SIGNAL
# =========================================

async def signal(update: Update, context: ContextTypes.DEFAULT_TYPE):

    global last_analysis

    if not allowed(update):
        return

    msg = await update.effective_message.reply_text(

        "🧠 GOLD AI анализирует рынок...\n\n"
        "Проверяю M5, M15, H1 и H4.\n"
        "Подготавливаю индикаторы..."

    )

    try:

        answer = await asyncio.to_thread(
            full_analysis
        )

        last_analysis = answer

        await msg.edit_text(
            answer[:4000]
        )

        # Остальные части при необходимости
        for i in range(4000, len(answer), 4000):

            await context.bot.send_message(
                chat_id=CHAT_ID,
                text=answer[i:i + 4000]
            )

    except Exception as e:

        log.exception("Ошибка анализа")

        error = str(e)

        await msg.edit_text(

            "❌ ОШИБКА АНАЛИЗА\n\n"

            + error[:3000]

            + "\n\nПопробуй позже. "
            "Не открывай сделку по непроверенным данным."

        )


# =========================================
# STATUS
# =========================================

async def status(update: Update, context: ContextTypes.DEFAULT_TYPE):

    if not allowed(update):
        return

    await update.effective_message.reply_text(

        "🟢 GOLD AI запущен.\n\n"

        "Рынок: XAU/USD\n"

        f"Модель: {MODEL}\n"

        "Таймфреймы: M5 / M15 / H1 / H4\n"

        "Индикаторы: EMA / RSI / MACD / ATR\n"

        "Автоматическое открытие сделок: ВЫКЛЮЧЕНО.\n\n"

        "Введи /signal для анализа."

    )


# =========================================
# WHY
# =========================================

async def why(update: Update, context: ContextTypes.DEFAULT_TYPE):

    if not allowed(update):
        return

    await update.effective_message.reply_text(
        last_analysis[:4000]
    )


# =========================================
# RISK
# =========================================

async def risk(update: Update, context: ContextTypes.DEFAULT_TYPE):

    if not allowed(update):
        return

    await update.effective_message.reply_text(

        "⚖️ GOLD AI — УПРАВЛЕНИЕ РИСКОМ\n\n"

        "1. Не рискуй всем депозитом.\n"
        "2. Всегда устанавливай Stop Loss.\n"
        "3. Не увеличивай лот после убытка.\n"
        "4. Не входи без подтверждения.\n"
        "5. Учитывай спред брокера.\n"
        "6. Не торгуй на эмоциях.\n"
        "7. Сначала тестируй на DEMO.\n\n"

        "Бот не открывает сделки автоматически."

    )


# =========================================
# HELP
# =========================================

async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE):

    if not allowed(update):
        return

    await update.effective_message.reply_text(

        "📚 GOLD AI — КОМАНДЫ\n\n"

        "/start — главное меню\n"
        "/signal — анализ рынка\n"
        "/status — состояние бота\n"
        "/why — последний анализ\n"
        "/risk — правила риска\n"
        "/help — помощь"

    )


# =========================================
# ЗАПУСК
# =========================================

def main():

    global ai

    check_config()

    ai = OpenAI(
        api_key=OPENAI_API_KEY,
        timeout=90,
        max_retries=2
    )

    app = (
        Application.builder()
        .token(BOT_TOKEN)
        .build()
    )

    app.add_handler(
        CommandHandler("start", start)
    )

    app.add_handler(
        CommandHandler("signal", signal)
    )

    app.add_handler(
        CommandHandler("status", status)
    )

    app.add_handler(
        CommandHandler("why", why)
    )

    app.add_handler(
        CommandHandler("risk", risk)
    )

    app.add_handler(
        CommandHandler("help", help_command)
    )

    log.info("GOLD AI успешно запущен")

    app.run_polling()


if __name__ == "__main__":
    main()
