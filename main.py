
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

MODEL = os.getenv("OPENAI_MODEL", "gpt-4.1-mini").strip()

SYMBOL = "XAU/USD"
OUTPUT_SIZE = 300

TIMEFRAMES = {
    "M5": "5min",
    "M15": "15min",
    "H1": "1h",
    "H4": "4h"
}

# Сколько времени используем обычный кэш
CACHE_TTL = {
    "5min": 60,
    "15min": 180,
    "1h": 600,
    "4h": 1800
}

# Максимальный возраст резервных данных
MAX_STALE = {
    "5min": 600,
    "15min": 1800,
    "1h": 7200,
    "4h": 21600
}

API_URL = "https://api.twelvedata.com/time_series"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s"
)

log = logging.getLogger("GOLD-AI")

http = requests.Session()
http.headers.update({
    "User-Agent": "GOLD-AI/2.0"
})

ai = None

last_analysis = "Анализ ещё не проводился"

market_cache = {}
cache_lock = threading.Lock()
api_lock = threading.Lock()
analysis_lock = threading.Lock()

api_cooldown_until = 0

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
# КЭШ И РЕЗЕРВНЫЕ ДАННЫЕ
# =========================================

def get_cached(interval, allow_stale=False):

    with cache_lock:

        cached = market_cache.get(interval)

        if not cached:
            return None

        df, saved_time = cached

        age = time.monotonic() - saved_time

        if age <= CACHE_TTL[interval]:
            log.info("Используем свежий кэш %s", interval)
            return df.copy(), age, False

        if allow_stale and age <= MAX_STALE[interval]:
            log.warning(
                "Используем резервный кэш %s, возраст %.0f сек.",
                interval,
                age
            )
            return df.copy(), age, True

    return None


def save_cache(interval, df):

    with cache_lock:
        market_cache[interval] = (
            df.copy(),
            time.monotonic()
        )


# =========================================
# ПОЛУЧЕНИЕ СВЕЧЕЙ
# =========================================

def get_candles(interval):

    global api_cooldown_until

    # 1. Проверяем свежий кэш
    cached = get_cached(interval)

    if cached:
        return cached[0]

    # 2. Проверяем ограничение API
    if time.monotonic() < api_cooldown_until:

        cached = get_cached(interval, allow_stale=True)

        if cached:
            return cached[0]

        raise MarketDataError(
            "Twelve Data временно ограничил запросы. "
            "Нет сохранённых данных для этого таймфрейма."
        )

    params = {
        "symbol": SYMBOL,
        "interval": interval,
        "outputsize": OUTPUT_SIZE,
        "apikey": TWELVE_KEY,
        "timezone": "UTC",
        "format": "JSON"
    }

    error_message = None

    # Все запросы к API выполняются последовательно
    with api_lock:

        # Повторно проверяем кэш после ожидания блокировки
        cached = get_cached(interval)

        if cached:
            return cached[0]

        try:

            response = http.get(
                API_URL,
                params=params,
                timeout=(10, 25)
            )

            if response.status_code == 429:

                retry = response.headers.get(
                    "Retry-After",
                    "60"
                )

                try:
                    wait = min(max(int(retry), 15), 300)
                except (ValueError, TypeError):
                    wait = 60

                api_cooldown_until = (
                    time.monotonic() + wait
                )

                raise MarketDataError(
                    f"Twelve Data: лимит запросов 429. "
                    f"Повтор через {wait} секунд."
                )

            response.raise_for_status()

            data = response.json()

            if data.get("status") == "error" or "values" not in data:

                message = data.get(
                    "message",
                    "Нет рыночных данных"
                )

                code = str(data.get("code", ""))

                if code == "429":
                    api_cooldown_until = (
                        time.monotonic() + 60
                    )

                raise MarketDataError(
                    f"Twelve Data: {message}"
                )

            df = pd.DataFrame(data["values"])

            required = [
                "datetime",
                "open",
                "high",
                "low",
                "close"
            ]

            if not all(
                col in df.columns for col in required
            ):
                raise MarketDataError(
                    "В ответе отсутствуют необходимые поля."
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
                    f"Недостаточно свечей: {len(df)}"
                )

            save_cache(interval, df)

            log.info(
                "Получено %s свечей: %s",
                len(df),
                interval
            )

            return df

        except MarketDataError as e:
            error_message = str(e)

        except requests.exceptions.Timeout:
            error_message = "Таймаут Twelve Data."

        except requests.exceptions.HTTPError as e:
            error_message = f"HTTP ошибка: {e}"

        except requests.exceptions.RequestException as e:
            error_message = f"Ошибка подключения: {e}"

        except (ValueError, KeyError) as e:
            error_message = f"Ошибка обработки данных: {e}"

    # 3. При ошибке пробуем резервный кэш
    cached = get_cached(interval, allow_stale=True)

    if cached:

        log.warning(
            "Используются резервные данные %s",
            interval
        )

        return cached[0]

    raise MarketDataError(
        str(error_message)
        + " Нет актуального резервного кэша."
    )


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

        candle_time = last["datetime"]

        age_seconds = max(
            0,
            (
                datetime.now(timezone.utc)
                - candle_time.to_pydatetime()
            ).total_seconds()
        )

        stale = age_seconds > MAX_STALE[interval]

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

            "last_candle_utc": str(candle_time),

            "data_age_minutes": round(
                age_seconds / 60, 1
            ),

            "stale": stale,

            "candles": candles
        }

    return result


# =========================================
# GOLD AI
# =========================================

def ask_ai(market):

    instructions = """
Ты — GOLD AI, аналитик рынка XAU/USD.

ОТВЕЧАЙ ТОЛЬКО НА РУССКОМ ЯЗЫКЕ.

АНАЛИЗ:

H4 — глобальный тренд.
H1 — подтверждение тренда.
M15 — структура рынка.
M5 — точка входа.

ИНДИКАТОРЫ:

EMA20, EMA50, EMA200, RSI, MACD, ATR.

ИЩИ:

- Поддержку и сопротивление.
- Пробои и ложные пробои.
- Развороты.
- Импульсы и откаты.
- Подтверждение BUY и SELL.

СТРОГИЕ ПРАВИЛА:

1. Не выдумывай цены.
2. Не выдумывай новости.
3. Не обещай прибыль.
4. Не придумывай вероятность успеха.
5. Если нет сигнала — WAIT.
6. Не входи против сильного тренда без подтверждения.
7. Учитывай ATR для Stop Loss.
8. Не считай незакрытые свечи подтверждёнными.
9. Не придумывай поддержку и сопротивление.
10. Учитывай возраст котировок.

ВАЖНО:

Если M5.stale = true, запрещено давать
торговый сигнал BUY или SELL.

Если M5.data_age_minutes превышает 10,
выбирай WAIT.

Если данные разных таймфреймов противоречат
друг другу, выбирай WAIT.

Если данные недостаточно свежие,
обязательно предупреди пользователя.

Не выдавай старые котировки за текущие.

ФОРМАТ:

🎯 GOLD AI — XAU/USD

📊 НАПРАВЛЕНИЕ:
BUY / SELL / WAIT

💰 ПОСЛЕДНЯЯ ЦЕНА:

🕒 СВЕЖЕСТЬ ДАННЫХ:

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

🧠 ПОЧЕМУ:

Если вход не подтверждён —
укажи WAIT и не придумывай цены сделки.

Не давай финансовых гарантий.
"""

    response = ai.responses.create(

        model=MODEL,

        instructions=instructions,

        input=(
            "Проанализируй следующие данные XAU/USD.\n"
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
        raise RuntimeError("AI вернул пустой ответ.")

    return answer


# =========================================
# ПОЛНЫЙ АНАЛИЗ
# =========================================

def full_analysis():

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

        "🤖 GOLD AI — ТВОЙ AI-АНАЛИТИК\n\n"

        "Я анализирую XAU/USD.\n\n"

        "/signal — полный анализ\n"
        "/status — состояние бота\n"
        "/why — последний анализ\n"
        "/risk — управление риском\n"
        "/help — помощь\n\n"

        "Если сигнал не подтверждён, я выбираю WAIT."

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
        "Рассчитываю индикаторы..."

    )

    try:

        answer = await asyncio.to_thread(
            full_analysis
        )

        last_analysis = answer

        await msg.edit_text(answer[:4000])

        for i in range(4000, len(answer), 4000):

            await context.bot.send_message(
                chat_id=CHAT_ID,
                text=answer[i:i + 4000]
            )

    except Exception as e:

        log.exception("Ошибка анализа")

        await msg.edit_text(

            "❌ ОШИБКА АНАЛИЗА\n\n"
            + str(e)[:2500]
            + "\n\nПопробуй позже. "
            "Не открывай сделку без актуальных данных."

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

        "Кэширование: ВКЛ\n"
        "Резервные данные: ВКЛ\n"
        "Автоматические сделки: ВЫКЛ\n\n"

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
        "7. Сначала тестируй DEMO.\n\n"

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
        "/risk — управление риском\n"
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

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("signal", signal))
    app.add_handler(CommandHandler("status", status))
    app.add_handler(CommandHandler("why", why))
    app.add_handler(CommandHandler("risk", risk))
    app.add_handler(CommandHandler("help", help_command))

    log.info("GOLD AI успешно запущен")

    app.run_polling()


if __name__ == "__main__":
    main()
