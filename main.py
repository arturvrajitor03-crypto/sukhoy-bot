
import os
import asyncio
import logging
import threading
import time
from datetime import datetime, timedelta, timezone

import pandas as pd
import requests
from openai import OpenAI
from telegram import Update
from telegram.ext import (
    Application,
    CommandHandler,
    ContextTypes,
)

# =========================================================
# GOLD AI PRO — НАСТРОЙКИ
# =========================================================

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY", "").strip()
TWELVE_DATA_API_KEY = os.getenv("TWELVE_DATA_API_KEY", "").strip()

OPENAI_MODEL = os.getenv(
    "OPENAI_MODEL", "gpt-4.1-mini"
).strip()

SYMBOL = os.getenv("SYMBOL", "XAU/USD").strip()

CHAT_ID_ENV = os.getenv("CHAT_ID", "").strip()
ADMIN_CHAT_ID_ENV = os.getenv("ADMIN_CHAT_ID", "").strip()

# По умолчанию мониторинг выключен
AUTO_ALERTS = (
    os.getenv("AUTO_ALERTS", "false").strip().lower() == "true"
)

try:
    MONITOR_INTERVAL = max(
        900,
        int(os.getenv("MONITOR_INTERVAL_SECONDS", "900"))
    )
except ValueError:
    MONITOR_INTERVAL = 900

TWELVE_URL = "https://api.twelvedata.com/time_series"

TIMEFRAMES = {
    "M15": ("15min", 15),
    "H1": ("1h", 60),
    "H4": ("4h", 240),
}

MAX_AGE_MINUTES = {
    "M15": 45,
    "H1": 150,
    "H4": 600,
}

# Время использования кэша
CACHE_TTL_SECONDS = {
    "M15": 600,
    "H1": 1800,
    "H4": 3600,
}

CANDLE_OUTPUTSIZE = 250
REQUEST_TIMEOUT = 25

DEFAULT_API_COOLDOWN = 900

# Минимальная пауза между запросами
MIN_API_REQUEST_INTERVAL = 8.5

# =========================================================
# ЛОГИ
# =========================================================

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s",
)

logger = logging.getLogger("GOLD_AI_PRO")

# =========================================================
# ГЛОБАЛЬНЫЕ ПЕРЕМЕННЫЕ
# =========================================================

api_lock = threading.Lock()
analysis_lock = threading.Lock()

cache = {}

api_cooldown_until = None
last_api_request_at = 0.0

last_alert_key = None

monitor_enabled = AUTO_ALERTS
monitor_task = None

alert_chat_id = (
    int(CHAT_ID_ENV)
    if CHAT_ID_ENV.isdigit()
    else None
)

admin_chat_id = (
    int(ADMIN_CHAT_ID_ENV)
    if ADMIN_CHAT_ID_ENV.isdigit()
    else None
)

openai_client = None

if OPENAI_API_KEY:
    openai_client = OpenAI(
        api_key=OPENAI_API_KEY,
        timeout=30,
        max_retries=1,
    )

# =========================================================
# ПРОВЕРКА НАСТРОЕК
# =========================================================

def check_settings():

    missing = []

    if not BOT_TOKEN:
        missing.append("BOT_TOKEN")

    if not TWELVE_DATA_API_KEY:
        missing.append("TWELVE_DATA_API_KEY")

    if missing:
        raise RuntimeError(
            "Не заданы переменные Render: "
            + ", ".join(missing)
        )


# =========================================================
# API COOLDOWN
# =========================================================

def set_api_cooldown(seconds=DEFAULT_API_COOLDOWN):

    global api_cooldown_until

    seconds = max(60, int(seconds))

    api_cooldown_until = (
        datetime.now(timezone.utc)
        + timedelta(seconds=seconds)
    )

    logger.warning(
        "Twelve Data: пауза %s секунд.",
        seconds,
    )


def get_cooldown_remaining():

    if api_cooldown_until is None:
        return 0

    remaining = (
        api_cooldown_until
        - datetime.now(timezone.utc)
    ).total_seconds()

    return max(0, int(remaining))


def is_limit_error(data):

    if not isinstance(data, dict):
        return False

    message = str(data.get("message", "")).lower()
    code = str(data.get("code", "")).lower()
    status = str(data.get("status", "")).lower()

    words = (
        "limit",
        "credit",
        "too many",
        "quota",
        "rate",
        "exceeded",
        "exhausted",
        "per minute",
        "per day",
    )

    return (
        code == "429"
        or status == "error"
        and any(word in message for word in words)
        or any(word in message for word in words)
    )


def get_limit_wait(data):

    message = str(
        data.get("message", "")
    ).lower()

    if (
        "daily" in message
        or "per day" in message
        or "daily credits" in message
    ):
        return 3600

    return DEFAULT_API_COOLDOWN


# =========================================================
# ИНДИКАТОРЫ
# =========================================================

def calculate_indicators(df):

    df = df.copy()

    close = df["close"]

    # EMA 20 / 50 / 200

    df["EMA20"] = close.ewm(
        span=20,
        adjust=False,
    ).mean()

    df["EMA50"] = close.ewm(
        span=50,
        adjust=False,
    ).mean()

    df["EMA200"] = close.ewm(
        span=200,
        adjust=False,
    ).mean()

    # RSI

    delta = close.diff()

    gain = delta.clip(lower=0)
    loss = -delta.clip(upper=0)

    avg_gain = gain.ewm(
        alpha=1 / 14,
        adjust=False,
        min_periods=14,
    ).mean()

    avg_loss = loss.ewm(
        alpha=1 / 14,
        adjust=False,
        min_periods=14,
    ).mean()

    rs = avg_gain / avg_loss.replace(
        0,
        float("nan"),
    )

    rsi = 100 - (100 / (1 + rs))

    rsi = rsi.mask(
        (avg_loss == 0) & (avg_gain > 0),
        100,
    )

    rsi = rsi.mask(
        (avg_gain == 0) & (avg_loss > 0),
        0,
    )

    df["RSI"] = rsi.fillna(50)

    # MACD

    ema12 = close.ewm(
        span=12,
        adjust=False,
    ).mean()

    ema26 = close.ewm(
        span=26,
        adjust=False,
    ).mean()

    df["MACD"] = ema12 - ema26

    df["MACD_SIGNAL"] = df["MACD"].ewm(
        span=9,
        adjust=False,
    ).mean()

    df["MACD_HIST"] = (
        df["MACD"] - df["MACD_SIGNAL"]
    )

    # ATR

    previous_close = close.shift(1)

    tr1 = df["high"] - df["low"]

    tr2 = (
        df["high"] - previous_close
    ).abs()

    tr3 = (
        df["low"] - previous_close
    ).abs()

    true_range = pd.concat(
        [tr1, tr2, tr3],
        axis=1,
    ).max(axis=1)

    df["ATR"] = true_range.ewm(
        alpha=1 / 14,
        adjust=False,
        min_periods=14,
    ).mean()

    return df.dropna().reset_index(drop=True)


# =========================================================
# ПОЛУЧЕНИЕ СВЕЧЕЙ
# =========================================================

def fetch_candles(timeframe_name):

    global api_cooldown_until
    global last_api_request_at

    if timeframe_name not in TIMEFRAMES:
        raise ValueError(
            f"Неизвестный таймфрейм: {timeframe_name}"
        )

    interval, minutes = TIMEFRAMES[timeframe_name]

    # Один общий замок для всех API-запросов
    with api_lock:

        now = datetime.now(timezone.utc)

        cached = cache.get(timeframe_name)

        cached_df = None
        cache_age = None

        # -------------------------------------------------
        # ПРОВЕРКА КЭША
        # -------------------------------------------------

        if cached:

            cache_time, cached_df = cached

            cache_age = (
                now - cache_time
            ).total_seconds()

            if cache_age < CACHE_TTL_SECONDS[timeframe_name]:

                logger.info(
                    "Кэш %s: %.0f сек.",
                    timeframe_name,
                    cache_age,
                )

                return cached_df.copy()

        # -------------------------------------------------
        # ПРОВЕРКА COOLDOWN
        # -------------------------------------------------

        cooldown = get_cooldown_remaining()

        if cooldown > 0:

            if cached_df is not None:

                logger.warning(
                    "API ограничен. Используем кэш %s.",
                    timeframe_name,
                )

                return cached_df.copy()

            raise RuntimeError(
                "Twelve Data временно ограничил запросы. "
                f"Повторная попытка через {cooldown} секунд."
            )

        # -------------------------------------------------
        # ПАУЗА МЕЖДУ ЗАПРОСАМИ
        # -------------------------------------------------

        elapsed = (
            time.monotonic() - last_api_request_at
        )

        wait_time = (
            MIN_API_REQUEST_INTERVAL - elapsed
        )

        if wait_time > 0:

            logger.info(
                "Пауза перед API-запросом: %.1f сек.",
                wait_time,
            )

            time.sleep(wait_time)

        # -------------------------------------------------
        # ЗАПРОС TWELVE DATA
        # -------------------------------------------------

        params = {
            "symbol": SYMBOL,
            "interval": interval,
            "outputsize": CANDLE_OUTPUTSIZE,
            "order": "ASC",
            "timezone": "UTC",
            "apikey": TWELVE_DATA_API_KEY,
        }

        try:

            last_api_request_at = time.monotonic()

            response = requests.get(
                TWELVE_URL,
                params=params,
                timeout=REQUEST_TIMEOUT,
            )

            if response.status_code == 429:

                retry_after = response.headers.get(
                    "Retry-After",
                    DEFAULT_API_COOLDOWN,
                )

                try:
                    wait_seconds = max(
                        60,
                        int(retry_after),
                    )
                except (TypeError, ValueError):
                    wait_seconds = DEFAULT_API_COOLDOWN

                set_api_cooldown(wait_seconds)

                if cached_df is not None:
                    return cached_df.copy()

                raise RuntimeError(
                    "Превышен лимит Twelve Data. "
                    f"Повторная попытка через {wait_seconds} секунд."
                )

            if response.status_code in (401, 403):

                raise RuntimeError(
                    "Twelve Data отказал в доступе. "
                    "Проверь API-ключ и настройки тарифа."
                )

            response.raise_for_status()

            data = response.json()

        except requests.exceptions.Timeout:

            logger.exception(
                "Таймаут Twelve Data."
            )

            if cached_df is not None:
                return cached_df.copy()

            raise RuntimeError(
                "Twelve Data не ответил вовремя."
            )

        except requests.exceptions.RequestException as error:

            logger.exception(
                "Ошибка соединения с Twelve Data."
            )

            if cached_df is not None:
                return cached_df.copy()

            raise RuntimeError(
                f"Ошибка соединения с Twelve Data: {error}"
            )

        except ValueError:

            raise RuntimeError(
                "Twelve Data вернул некорректный JSON."
            )

        # -------------------------------------------------
        # ПРОВЕРКА ОТВЕТА API
        # -------------------------------------------------

        if not isinstance(data, dict):

            raise RuntimeError(
                "Twelve Data вернул неожиданный формат."
            )

        if "values" not in data:

            if is_limit_error(data):

                wait_seconds = get_limit_wait(data)

                set_api_cooldown(wait_seconds)

                logger.error(
                    "Ответ Twelve Data об ограничении: %s",
                    str(data.get("message", ""))[:300],
                )

                if cached_df is not None:
                    return cached_df.copy()

                raise RuntimeError(
                    "Превышен лимит Twelve Data. "
                    f"Повторная попытка через {wait_seconds} секунд."
                )

            message = (
                data.get("message")
                or data.get("code")
                or str(data)
            )

            logger.error(
                "Ошибка Twelve Data: %s",
                str(message)[:300],
            )

            raise RuntimeError(
                f"Twelve Data: {message}"
            )

        # -------------------------------------------------
        # ОБРАБОТКА СВЕЧЕЙ
        # -------------------------------------------------

        df = pd.DataFrame(data["values"])

        required = [
            "datetime",
            "open",
            "high",
            "low",
            "close",
        ]

        for column in required:

            if column not in df.columns:

                raise RuntimeError(
                    f"Отсутствует поле {column}."
                )

        df["datetime"] = pd.to_datetime(
            df["datetime"],
            utc=True,
            errors="coerce",
        )

        for column in [
            "open",
            "high",
            "low",
            "close",
        ]:

            df[column] = pd.to_numeric(
                df[column],
                errors="coerce",
            )

        df = df.dropna(
            subset=required
        )

        df = df.sort_values(
            "datetime"
        ).reset_index(drop=True)

        # -------------------------------------------------
        # ТОЛЬКО ЗАКРЫТЫЕ СВЕЧИ
        # -------------------------------------------------

        candle_duration = timedelta(
            minutes=minutes
        )

        now = datetime.now(timezone.utc)

        closed_before = (
            now - timedelta(seconds=3)
        )

        df = df[
            df["datetime"] + candle_duration
            <= closed_before
        ].copy()

        if len(df) < 220:

            raise RuntimeError(
                f"Недостаточно закрытых свечей {timeframe_name}: "
                f"{len(df)}. Нужно минимум 220."
            )

        # -------------------------------------------------
        # ИНДИКАТОРЫ
        # -------------------------------------------------

        df = calculate_indicators(df)

        if len(df) < 20:

            raise RuntimeError(
                f"Недостаточно данных после индикаторов: {timeframe_name}."
            )

        # -------------------------------------------------
        # СОХРАНЕНИЕ КЭША
        # -------------------------------------------------

        cache[timeframe_name] = (
            datetime.now(timezone.utc),
            df.copy(),
        )

        logger.info(
            "Получены свечи %s: %s",
            timeframe_name,
            len(df),
        )

        return df.copy()


# =========================================================
# ПРОВЕРКА СВЕЖЕСТИ
# =========================================================

def check_data_age(name, df):

    if df.empty:

        raise RuntimeError(
            f"{name}: нет свечей."
        )

    last_time = df.iloc[-1]["datetime"]

    minutes = TIMEFRAMES[name][1]

    candle_close_time = (
        last_time + timedelta(minutes=minutes)
    )

    now = datetime.now(timezone.utc)

    age = (
        now - candle_close_time
    ).total_seconds() / 60

    max_age = MAX_AGE_MINUTES[name]

    if age < -1:

        raise RuntimeError(
            f"{name}: свеча ещё не закрылась."
        )

    if age > max_age:

        raise RuntimeError(
            f"{name}: данные устарели "
            f"({age:.0f} минут, максимум {max_age}). "
            "Сигнал не выдаётся."
        )

    return max(0, age)


# =========================================================
# НАПРАВЛЕНИЕ ТРЕНДА
# =========================================================

def trend_direction(row):

    close = float(row["close"])

    ema20 = float(row["EMA20"])
    ema50 = float(row["EMA50"])
    ema200 = float(row["EMA200"])

    if (
        close > ema20
        and ema20 > ema50
        and ema50 > ema200
    ):
        return "BUY"

    if (
        close < ema20
        and ema20 < ema50
        and ema50 < ema200
    ):
        return "SELL"

    return "NEUTRAL"


# =========================================================
# ПОСТРОЕНИЕ СИГНАЛА
# =========================================================

def build_signal(data, require_h4=True):

    m15 = data["M15"].iloc[-1]
    h1 = data["H1"].iloc[-1]

    h4 = None

    if require_h4:
        h4 = data["H4"].iloc[-1]

    m15_trend = trend_direction(m15)
    h1_trend = trend_direction(h1)

    h4_trend = (
        trend_direction(h4)
        if h4 is not None
        else "NOT_CHECKED"
    )

    rsi = float(m15["RSI"])
    macd_hist = float(m15["MACD_HIST"])

    buy_momentum = (
        50 <= rsi <= 70
        and macd_hist > 0
    )

    sell_momentum = (
        30 <= rsi <= 50
        and macd_hist < 0
    )

    buy_conditions = [
        m15_trend == "BUY",
        h1_trend == "BUY",
        buy_momentum,
    ]

    sell_conditions = [
        m15_trend == "SELL",
        h1_trend == "SELL",
        sell_momentum,
    ]

    if require_h4:

        buy_conditions.append(
            h4_trend == "BUY"
        )

        sell_conditions.append(
            h4_trend == "SELL"
        )

    buy_score = sum(buy_conditions)
    sell_score = sum(sell_conditions)

    needed = len(buy_conditions)

    candle_time = data["M15"].iloc[-1]["datetime"]

    common = {
        "buy_score": buy_score,
        "sell_score": sell_score,
        "needed": needed,
        "price": float(m15["close"]),
        "rsi": rsi,
        "atr": float(m15["ATR"]),
        "m15_trend": m15_trend,
        "h1_trend": h1_trend,
        "h4_trend": h4_trend,
        "candle_time": candle_time,
    }

    if buy_score == needed:

        side = "BUY"

    elif sell_score == needed:

        side = "SELL"

    else:

        return {
            **common,
            "side": "WAIT",
            "reason": "Нет полного совпадения условий",
        }

    # Расчёт уровней ATR

    entry = float(m15["close"])
    atr = float(m15["ATR"])

    if atr <= 0:

        raise RuntimeError(
            "Некорректное значение ATR."
        )

    risk_distance = 1.5 * atr

    if side == "BUY":

        stop_loss = entry - risk_distance

        tp1 = entry + risk_distance
        tp2 = entry + risk_distance * 2
        tp3 = entry + risk_distance * 3

    else:

        stop_loss = entry + risk_distance

        tp1 = entry - risk_distance
        tp2 = entry - risk_distance * 2
        tp3 = entry - risk_distance * 3

    if side == "BUY":

        valid_levels = (
            stop_loss < entry < tp1 < tp2 < tp3
        )

    else:

        valid_levels = (
            tp3 < tp2 < tp1 < entry < stop_loss
        )

    if not valid_levels:

        raise RuntimeError(
            "Проверка уровней SL/TP не пройдена."
        )

    return {
        **common,
        "side": side,
        "reason": "Все технические условия совпали",
        "entry": entry,
        "stop_loss": stop_loss,
        "tp1": tp1,
        "tp2": tp2,
        "tp3": tp3,
    }


# =========================================================
# OPENAI — АНАЛИТИЧЕСКИЙ КОММЕНТАРИЙ
# =========================================================

def get_ai_comment(signal):

    if not openai_client:

        return (
            "AI-комментарий отключён: "
            "OpenAI не подключён."
        )

    prompt = f"""
Ты аналитический помощник по XAU/USD.
Отвечай только на русском языке.

Техническая система уже рассчитала направление.
Ты не должен менять BUY на SELL или наоборот.

Не придумывай новости, цены, вероятности или данные.

Данные:
Направление: {signal['side']}
Цена закрытия M15: {signal['price']:.2f}
RSI: {signal['rsi']:.2f}
Тренд M15: {signal['m15_trend']}
Тренд H1: {signal['h1_trend']}
Тренд H4: {signal['h4_trend']}
ATR: {signal.get('atr', 0):.2f}

Уровни:
Entry: {signal.get('entry', 0):.2f}
SL: {signal.get('stop_loss', 0):.2f}
TP1: {signal.get('tp1', 0):.2f}
TP2: {signal.get('tp2', 0):.2f}
TP3: {signal.get('tp3', 0):.2f}

Кратко объясни:
1. Почему система увидела это направление.
2. Что может отменить сигнал.
3. Что проверить перед входом.

Не добавляй новые уровни.
Не обещай прибыль.
"""

    try:

        response = openai_client.responses.create(
            model=OPENAI_MODEL,
            input=prompt,
        )

        result = response.output_text

        if result:
            return result.strip()

        return "AI не вернул комментарий."

    except Exception:

        logger.exception(
            "Ошибка OpenAI"
        )

        return (
            "AI-комментарий временно недоступен. "
            "Технические уровни рассчитаны системой."
        )


# =========================================================
# ОБЩИЙ ТЕХНИЧЕСКИЙ АНАЛИЗ
# =========================================================

def technical_analysis():

    with analysis_lock:

        data = {}
        ages = {}

        for name in ["M15", "H1", "H4"]:

            df = fetch_candles(name)

            ages[name] = check_data_age(
                name,
                df,
            )

            data[name] = df

        signal = build_signal(
            data,
            require_h4=True,
        )

        signal["ages"] = ages
        signal["data_status"] = "FRESH"

        return signal


# =========================================================
# ПОЛНЫЙ АНАЛИЗ
# =========================================================

def full_analysis():

    signal = technical_analysis()

    if signal["side"] in ("BUY", "SELL"):

        signal["ai_comment"] = get_ai_comment(
            signal
        )

    return signal


# =========================================================
# ФОРМАТИРОВАНИЕ СИГНАЛА
# =========================================================

def format_signal(signal):

    side = signal["side"]

    if side == "BUY":
        title = "🟢 BUY — ПОКУПКА"

    elif side == "SELL":
        title = "🔴 SELL — ПРОДАЖА"

    else:
        title = "🟡 WAIT — ОЖИДАНИЕ"

    lines = [
        "🥇 GOLD AI PRO",
        "━━━━━━━━━━━━━━━━",
        title,
        "",
        f"Инструмент: {SYMBOL}",
        f"Цена: {signal['price']:.2f}",
        f"RSI M15: {signal['rsi']:.2f}",
        "",
        f"Тренд M15: {signal['m15_trend']}",
        f"Тренд H1: {signal['h1_trend']}",
        f"Тренд H4: {signal['h4_trend']}",
        "",
        f"BUY условия: {signal['buy_score']}/{signal['needed']}",
        f"SELL условия: {signal['sell_score']}/{signal['needed']}",
        "",
    ]

    if side in ("BUY", "SELL"):

        lines.extend([
            "📍 УРОВНИ СДЕЛКИ",
            f"Вход: {signal['entry']:.2f}",
            f"Stop Loss: {signal['stop_loss']:.2f}",
            f"Take Profit 1: {signal['tp1']:.2f}",
            f"Take Profit 2: {signal['tp2']:.2f}",
            f"Take Profit 3: {signal['tp3']:.2f}",
            "",
            "🤖 AI АНАЛИЗ",
            signal.get("ai_comment", ""),
            "",
        ])

    else:

        lines.extend([
            "Причина: " + signal["reason"],
            "Система не видит полного совпадения условий.",
            "",
        ])

    if "ages" in signal:

        lines.append(
            "🕒 Возраст последних закрытых свечей:"
        )

        for name, age in signal["ages"].items():

            lines.append(
                f"{name}: {age:.1f} мин."
            )

    lines.extend([
        "",
        "⚠️ Аналитический сигнал не гарантирует прибыль.",
        "Проверь спред, исполнение и риск перед входом.",
    ])

    return "\n".join(lines)


# =========================================================
# ПРОВЕРКА ДОСТУПА
# =========================================================

def is_admin(update):

    if admin_chat_id is None:
        return True

    if update.effective_chat is None:
        return False

    return (
        update.effective_chat.id == admin_chat_id
    )


# =========================================================
# /START
# =========================================================

async def start_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):

    global alert_chat_id

    if update.message is None:
        return

    if alert_chat_id is None:
        alert_chat_id = update.effective_chat.id

    message = """
🥇 GOLD AI PRO

Бот для технического анализа XAU/USD.

Команды:

/signal — полный анализ рынка
/status — состояние бота
/why — объяснение условий сигнала
/risk — правила управления риском
/monitor_on — включить уведомления
/monitor_off — выключить уведомления
/help — помощь

Таймфреймы: M15, H1 и H4.

Индикаторы:
EMA20, EMA50, EMA200, RSI, MACD и ATR.

Автоматические уведомления приходят
при появлении нового технического сигнала.
"""

    await update.message.reply_text(message)


# =========================================================
# /SIGNAL
# =========================================================

async def signal_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):

    if update.message is None:
        return

    await update.message.reply_text(
        "⏳ Проверяю XAU/USD.\n"
        "Использую кэш и проверяю свечи M15, H1 и H4..."
    )

    try:

        signal = await asyncio.to_thread(
            full_analysis
        )

        await update.message.reply_text(
            format_signal(signal)
        )

    except Exception as error:

        logger.exception(
            "Ошибка команды SIGNAL"
        )

        await update.message.reply_text(
            "❌ Анализ не выполнен.\n\n"
            f"Причина: {str(error)[:400]}\n\n"
            "Система не выдаёт сигнал без свежих данных."
        )


# =========================================================
# /STATUS
# =========================================================

async def status_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):

    if update.message is None:
        return

    chat_text = (
        str(alert_chat_id)
        if alert_chat_id is not None
        else "не задан"
    )

    cooldown = get_cooldown_remaining()

    cooldown_text = (
        f"{cooldown} сек."
        if cooldown > 0
        else "нет"
    )

    cached_text = []

    for name in ["M15", "H1", "H4"]:

        cached = cache.get(name)

        if cached:

            age = (
                datetime.now(timezone.utc)
                - cached[0]
            ).total_seconds()

            cached_text.append(
                f"{name}: кэш {age:.0f} сек."
            )

        else:

            cached_text.append(
                f"{name}: нет данных"
            )

    message = (
        "🥇 GOLD AI PRO — STATUS\n"
        "━━━━━━━━━━━━━━━━\n"
        f"Инструмент: {SYMBOL}\n"
        f"OpenAI: {'подключён' if openai_client else 'не подключён'}\n"
        f"Twelve Data: {'ключ задан' if TWELVE_DATA_API_KEY else 'нет ключа'}\n"
        f"Мониторинг: {'ВКЛЮЧЁН' if monitor_enabled else 'ВЫКЛЮЧЕН'}\n"
        f"Интервал: {MONITOR_INTERVAL} сек.\n"
        f"Ограничение API: {cooldown_text}\n"
        f"Чат уведомлений: {chat_text}\n\n"
        "КЭШ СВЕЧЕЙ:\n"
        + "\n".join(cached_text)
    )

    await update.message.reply_text(message)


# =========================================================
# /WHY
# =========================================================

async def why_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):

    message = """
📊 КАК РАБОТАЕТ GOLD AI PRO

EMA20:
Показывает краткосрочное направление.

EMA50:
Помогает определить среднесрочный тренд.

EMA200:
Фильтрует общее направление рынка.

RSI:
Оценивает силу движения.

MACD:
Проверяет импульс движения.

ATR:
Оценивает волатильность и помогает
рассчитать расстояние до Stop Loss.

BUY:
M15, H1 и H4 должны показывать восходящий тренд.
RSI и MACD должны подтверждать движение.

SELL:
Требования противоположные.

WAIT:
Если условия не совпадают, система ждёт.

Если данные устарели, сигнал не выдаётся.
"""

    await update.message.reply_text(message)


# =========================================================
# /RISK
# =========================================================

async def risk_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):

    message = """
🛡 УПРАВЛЕНИЕ РИСКОМ

1. Не рискуй большой частью депозита.
2. Для обучения можно использовать риск 0.5–1%.
3. Не передвигай Stop Loss дальше от входа.
4. Учитывай общий риск нескольких сделок.
5. Учитывай спред и проскальзывание.
6. Сначала тестируй сигналы на демосчёте.

Уровни рассчитываются по ATR.
Это не гарантирует достижение TP.

Бот не рассчитывает размер лота автоматически.
"""

    await update.message.reply_text(message)


# =========================================================
# /MONITOR_ON
# =========================================================

async def monitor_on_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):

    global monitor_enabled
    global alert_chat_id

    if not is_admin(update):

        await update.message.reply_text(
            "Нет разрешения на управление мониторингом."
        )

        return

    monitor_enabled = True
    alert_chat_id = update.effective_chat.id

    await update.message.reply_text(
        "🟢 Автоматический мониторинг включён.\n"
        f"Проверка каждые {MONITOR_INTERVAL} секунд.\n"
        "Используются M15, H1 и H4."
    )


# =========================================================
# /MONITOR_OFF
# =========================================================

async def monitor_off_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):

    global monitor_enabled

    if not is_admin(update):

        await update.message.reply_text(
            "Нет разрешения на управление мониторингом."
        )

        return

    monitor_enabled = False

    await update.message.reply_text(
        "🔴 Автоматический мониторинг выключен."
    )


# =========================================================
# АНАЛИЗ МОНИТОРИНГА
# =========================================================

def monitor_analysis():

    return technical_analysis()


# =========================================================
# АВТОМАТИЧЕСКИЙ МОНИТОРИНГ
# =========================================================

async def monitor_loop(app: Application):

    global last_alert_key

    logger.info(
        "Автоматический мониторинг запущен."
    )

    while True:

        try:

            await asyncio.sleep(
                MONITOR_INTERVAL
            )

            if not monitor_enabled:
                continue

            if alert_chat_id is None:

                logger.warning(
                    "Чат для уведомлений не задан."
                )

                continue

            signal = await asyncio.to_thread(
                monitor_analysis
            )

            if signal["side"] not in ("BUY", "SELL"):
                continue

            candle_time = signal["candle_time"]

            alert_key = (
                signal["side"],
                str(candle_time),
            )

            if alert_key == last_alert_key:
                continue

            signal["ai_comment"] = await asyncio.to_thread(
                get_ai_comment,
                signal,
            )

            message = (
                "🔔 НОВЫЙ АВТОМАТИЧЕСКИЙ СИГНАЛ\n\n"
                + format_signal(signal)
            )

            await app.bot.send_message(
                chat_id=alert_chat_id,
                text=message,
            )

            last_alert_key = alert_key

            logger.info(
                "Отправлено уведомление: %s",
                signal["side"],
            )

        except asyncio.CancelledError:
            raise

        except Exception:

            logger.exception(
                "Ошибка автоматического мониторинга."
            )


# =========================================================
# /HELP
# =========================================================

async def help_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):

    await start_command(
        update,
        context,
    )


# =========================================================
# ЗАПУСК
# =========================================================

async def post_init(app: Application):

    global monitor_task

    monitor_task = asyncio.create_task(
        monitor_loop(app)
    )

    logger.info(
        "GOLD AI PRO успешно запущен."
    )

    logger.info(
        "Автоматический мониторинг: %s",
        "ВКЛЮЧЁН" if monitor_enabled else "ВЫКЛЮЧЕН",
    )


# =========================================================
# ОСТАНОВКА
# =========================================================

async def post_shutdown(app: Application):

    global monitor_task

    if monitor_task:

        monitor_task.cancel()

        try:
            await monitor_task

        except asyncio.CancelledError:
            pass

    logger.info(
        "GOLD AI PRO остановлен."
    )


# =========================================================
# MAIN
# =========================================================

def main():

    check_settings()

    app = (
        Application.builder()
        .token(BOT_TOKEN)
        .post_init(post_init)
        .post_shutdown(post_shutdown)
        .build()
    )

    app.add_handler(
        CommandHandler("start", start_command)
    )

    app.add_handler(
        CommandHandler("signal", signal_command)
    )

    app.add_handler(
        CommandHandler("status", status_command)
    )

    app.add_handler(
        CommandHandler("why", why_command)
    )

    app.add_handler(
        CommandHandler("risk", risk_command)
    )

    app.add_handler(
        CommandHandler("monitor_on", monitor_on_command)
    )

    app.add_handler(
        CommandHandler("monitor_off", monitor_off_command)
    )

    app.add_handler(
        CommandHandler("help", help_command)
    )

    logger.info(
        "Запускаю Telegram polling..."
    )

    app.run_polling(
        drop_pending_updates=True,
        allowed_updates=Update.ALL_TYPES,
    )


if __name__ == "__main__":
    main()
