
import os
import asyncio
import logging
import threading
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

OPENAI_MODEL = os.getenv("OPENAI_MODEL", "gpt-4.1-mini").strip()
SYMBOL = os.getenv("SYMBOL", "XAU/USD").strip()

CHAT_ID_ENV = os.getenv("CHAT_ID", "").strip()
ADMIN_CHAT_ID_ENV = os.getenv("ADMIN_CHAT_ID", "").strip()

AUTO_ALERTS = os.getenv("AUTO_ALERTS", "true").lower() == "true"
MONITOR_INTERVAL = int(os.getenv("MONITOR_INTERVAL_SECONDS", "900"))

TWELVE_URL = "https://api.twelvedata.com/time_series"

TIMEFRAMES = {
    "M5": ("5min", 5),
    "M15": ("15min", 15),
    "H1": ("1h", 60),
    "H4": ("4h", 240),
}

# Максимальный допустимый возраст последней закрытой свечи
MAX_AGE_MINUTES = {
    "M5": 20,
    "M15": 45,
    "H1": 150,
    "H4": 600,
}

REQUEST_TIMEOUT = 20
CACHE_SECONDS = 60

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
last_alert_key = None

monitor_enabled = AUTO_ALERTS
monitor_task = None

alert_chat_id = int(CHAT_ID_ENV) if CHAT_ID_ENV.isdigit() else None
admin_chat_id = int(ADMIN_CHAT_ID_ENV) if ADMIN_CHAT_ID_ENV.isdigit() else None

openai_client = None

if OPENAI_API_KEY:
    openai_client = OpenAI(api_key=OPENAI_API_KEY)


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
            "Не заданы обязательные переменные Render: "
            + ", ".join(missing)
        )


# =========================================================
# ПОЛУЧЕНИЕ РЫНОЧНЫХ ДАННЫХ
# =========================================================

def fetch_candles(timeframe_name):
    interval, minutes = TIMEFRAMES[timeframe_name]

    now = datetime.now(timezone.utc)

    cache_key = timeframe_name
    cached = cache.get(cache_key)

    if cached:
        cache_time, cached_df = cached

        if (now - cache_time).total_seconds() < CACHE_SECONDS:
            return cached_df.copy()

    params = {
        "symbol": SYMBOL,
        "interval": interval,
        "outputsize": 300,
        "order": "ASC",
        "timezone": "UTC",
        "apikey": TWELVE_DATA_API_KEY,
    }

    with api_lock:
        response = requests.get(
            TWELVE_URL,
            params=params,
            timeout=REQUEST_TIMEOUT,
        )

    response.raise_for_status()
    data = response.json()

    if "values" not in data:
        message = data.get("message") or data.get("code") or str(data)
        raise RuntimeError(f"Twelve Data: {message}")

    df = pd.DataFrame(data["values"])

    required = ["datetime", "open", "high", "low", "close"]

    for column in required:
        if column not in df.columns:
            raise RuntimeError(
                f"В ответе API отсутствует поле {column}"
            )

    df["datetime"] = pd.to_datetime(
        df["datetime"],
        utc=True,
        errors="coerce",
    )

    for column in ["open", "high", "low", "close"]:
        df[column] = pd.to_numeric(
            df[column],
            errors="coerce",
        )

    df = df.dropna(
        subset=["datetime", "open", "high", "low", "close"]
    )

    df = df.sort_values("datetime").reset_index(drop=True)

    # Удаляем незакрытую свечу.
    # Время datetime — время открытия свечи.
    candle_duration = timedelta(minutes=minutes)

    closed_before = now - timedelta(seconds=3)

    df = df[
        df["datetime"] + candle_duration <= closed_before
    ].copy()

    if len(df) < 220:
        raise RuntimeError(
            f"Недостаточно закрытых свечей для {timeframe_name}: "
            f"{len(df)}"
        )

    df = calculate_indicators(df)

    cache[cache_key] = (now, df.copy())

    return df


# =========================================================
# ИНДИКАТОРЫ
# =========================================================

def calculate_indicators(df):
    df = df.copy()

    close = df["close"]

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

    rs = avg_gain / avg_loss.replace(0, float("nan"))

    df["RSI"] = 100 - (100 / (1 + rs))

    df["RSI"] = df["RSI"].fillna(50)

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

    previous_close = close.shift(1)

    tr1 = df["high"] - df["low"]

    tr2 = (df["high"] - previous_close).abs()

    tr3 = (df["low"] - previous_close).abs()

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
# ПРОВЕРКА СВЕЖЕСТИ ДАННЫХ
# =========================================================

def check_data_age(name, df):
    last_time = df.iloc[-1]["datetime"]

    now = datetime.now(timezone.utc)

    age = (now - last_time).total_seconds() / 60

    max_age = MAX_AGE_MINUTES[name]

    if age < 0:
        raise RuntimeError(
            f"{name}: время свечи находится в будущем"
        )

    if age > max_age:
        raise RuntimeError(
            f"{name}: данные устарели "
            f"({age:.0f} минут, максимум {max_age})"
        )

    return age


# =========================================================
# НАПРАВЛЕНИЕ ТРЕНДА
# =========================================================

def trend_direction(row):
    close = float(row["close"])
    ema20 = float(row["EMA20"])
    ema50 = float(row["EMA50"])

    if close > ema20 > ema50:
        return "BUY"

    if close < ema20 < ema50:
        return "SELL"

    return "NEUTRAL"


# =========================================================
# ТЕХНИЧЕСКАЯ ПРОВЕРКА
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
        buy_conditions.append(h4_trend == "BUY")
        sell_conditions.append(h4_trend == "SELL")

    buy_score = sum(buy_conditions)
    sell_score = sum(sell_conditions)

    needed = len(buy_conditions)

    if buy_score == needed:
        side = "BUY"

    elif sell_score == needed:
        side = "SELL"

    else:
        return {
            "side": "WAIT",
            "reason": "Нет полного совпадения условий",
            "buy_score": buy_score,
            "sell_score": sell_score,
            "needed": needed,
            "price": float(m15["close"]),
            "rsi": rsi,
            "m15_trend": m15_trend,
            "h1_trend": h1_trend,
            "h4_trend": h4_trend,
        }

    entry = float(m15["close"])
    atr = float(m15["ATR"])

    if atr <= 0:
        raise RuntimeError("Некорректное значение ATR")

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

    # Независимая проверка геометрии сделки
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
            "Проверка уровней SL/TP не пройдена"
        )

    return {
        "side": side,
        "reason": "Все технические условия совпали",
        "buy_score": buy_score,
        "sell_score": sell_score,
        "needed": needed,
        "price": entry,
        "entry": entry,
        "stop_loss": stop_loss,
        "tp1": tp1,
        "tp2": tp2,
        "tp3": tp3,
        "atr": atr,
        "rsi": rsi,
        "m15_trend": m15_trend,
        "h1_trend": h1_trend,
        "h4_trend": h4_trend,
        "candle_time": data["M15"].iloc[-1]["datetime"],
    }


# =========================================================
# КОММЕНТАРИЙ OPENAI
# =========================================================

def get_ai_comment(signal):
    if not openai_client:
        return (
            "AI-комментарий отключён: "
            "не задан OPENAI_API_KEY."
        )

    prompt = f"""
Ты аналитический помощник по XAU/USD.
Отвечай только на русском языке.

Техническая система уже рассчитала направление.
Ты НЕ должен менять BUY на SELL или SELL на BUY.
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

Напиши кратко:
1. Почему система увидела это направление.
2. Какие факторы могут отменить сигнал.
3. Что трейдеру следует проверить перед входом.

Не добавляй новые торговые уровни.
Не обещай прибыль.
"""

    try:
        response = openai_client.responses.create(
            model=OPENAI_MODEL,
            input=prompt,
        )

        return response.output_text.strip()

    except Exception as error:
        logger.exception("Ошибка OpenAI")

        return (
            "AI-комментарий временно недоступен. "
            "Технические уровни рассчитаны системой. "
            f"Причина: {str(error)[:200]}"
        )


# =========================================================
# ПОЛНЫЙ АНАЛИЗ РЫНКА
# =========================================================

def full_analysis():
    with analysis_lock:
        data = {}

        ages = {}

        for name in ["M5", "M15", "H1", "H4"]:
            df = fetch_candles(name)

            ages[name] = check_data_age(name, df)

            data[name] = df

        signal = build_signal(
            data,
            require_h4=True,
        )

        signal["ages"] = ages

        if signal["side"] in ("BUY", "SELL"):
            signal["ai_comment"] = get_ai_comment(signal)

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
        lines.append("🕒 Возраст последних свечей:")

        for name, age in signal["ages"].items():
            lines.append(f"{name}: {age:.1f} мин.")

    lines.extend([
        "",
        "⚠️ Это аналитический сигнал, а не гарантия прибыли.",
        "Проверь спред, исполнение и риск перед входом.",
    ])

    return "\n".join(lines)


# =========================================================
# TELEGRAM: ПРОВЕРКА ДОСТУПА К МОНИТОРИНГУ
# =========================================================

def is_admin(update):
    if admin_chat_id is None:
        return True

    return update.effective_chat.id == admin_chat_id


# =========================================================
# КОМАНДА /START
# =========================================================

async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    global alert_chat_id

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

Анализирует M5, M15, H1 и H4.
Использует EMA, RSI, MACD и ATR.

Автоматические уведомления отправляются
только при совпадении технических условий.
"""

    await update.message.reply_text(message)


# =========================================================
# КОМАНДА /SIGNAL
# =========================================================

async def signal_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "⏳ Проверяю XAU/USD. Получаю свечи и рассчитываю индикаторы..."
    )

    try:
        signal = await asyncio.to_thread(full_analysis)

        await update.message.reply_text(
            format_signal(signal)
        )

    except Exception as error:
        logger.exception("Ошибка анализа")

        await update.message.reply_text(
            "❌ Не удалось выполнить анализ.\n"
            f"Причина: {str(error)[:500]}\n\n"
            "Попробуй позже или проверь API-ключ Twelve Data."
        )


# =========================================================
# КОМАНДА /STATUS
# =========================================================

async def status_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    global monitor_enabled

    chat_text = (
        str(alert_chat_id)
        if alert_chat_id is not None
        else "не задан"
    )

    message = (
        "🥇 GOLD AI PRO — STATUS\n"
        "━━━━━━━━━━━━━━━━\n"
        f"Инструмент: {SYMBOL}\n"
        f"OpenAI: {'подключён' if openai_client else 'не подключён'}\n"
        f"Twelve Data: {'ключ задан' if TWELVE_DATA_API_KEY else 'нет ключа'}\n"
        f"Мониторинг: {'ВКЛЮЧЁН' if monitor_enabled else 'ВЫКЛЮЧЕН'}\n"
        f"Интервал мониторинга: {MONITOR_INTERVAL} сек.\n"
        f"Чат уведомлений: {chat_text}\n"
    )

    await update.message.reply_text(message)


# =========================================================
# КОМАНДА /WHY
# =========================================================

async def why_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = """
📊 КАК РАБОТАЕТ GOLD AI PRO

EMA20 / EMA50:
Показывают направление краткосрочного тренда.

EMA200:
Используется для дополнительного понимания
общего направления рынка.

RSI:
Помогает оценить силу движения.

MACD:
Проверяет импульс движения.

ATR:
Оценивает волатильность и помогает
рассчитать расстояние до Stop Loss.

BUY:
Тренд M15 и H1 должен быть восходящим,
RSI и MACD должны подтверждать движение.
При полном анализе дополнительно проверяется H4.

SELL:
Требования противоположные.

WAIT:
Если условия не совпадают, система
не должна заставлять тебя открывать сделку.
"""

    await update.message.reply_text(message)


# =========================================================
# КОМАНДА /RISK
# =========================================================

async def risk_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = """
🛡 УПРАВЛЕНИЕ РИСКОМ

1. Не рискуй большой частью депозита.
2. Для обучения можно начать с риска 0.5–1% на сделку.
3. Не передвигай Stop Loss дальше от входа.
4. Не открывай несколько одинаковых сделок без расчёта общего риска.
5. Учитывай спред и возможное проскальзывание.
6. Сначала тестируй сигналы на демосчёте.

Уровни SL и TP в боте рассчитываются
по ATR, но это не гарантирует их достижение.

Бот не знает размер твоего депозита
и не рассчитывает размер лота автоматически.
"""

    await update.message.reply_text(message)


# =========================================================
# ВКЛЮЧИТЬ МОНИТОРИНГ
# =========================================================

async def monitor_on_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    global monitor_enabled, alert_chat_id

    if not is_admin(update):
        await update.message.reply_text("Нет разрешения на управление мониторингом.")
        return

    monitor_enabled = True
    alert_chat_id = update.effective_chat.id

    await update.message.reply_text(
        "🟢 Автоматический мониторинг включён.\n"
        f"Проверка каждые {MONITOR_INTERVAL} секунд.\n"
        "Уведомления будут приходить при появлении нового сигнала."
    )


# =========================================================
# ВЫКЛЮЧИТЬ МОНИТОРИНГ
# =========================================================

async def monitor_off_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    global monitor_enabled

    if not is_admin(update):
        await update.message.reply_text("Нет разрешения на управление мониторингом.")
        return

    monitor_enabled = False

    await update.message.reply_text(
        "🔴 Автоматический мониторинг выключен."
    )


# =========================================================
# АВТОМАТИЧЕСКАЯ ПРОВЕРКА РЫНКА
# =========================================================

def monitor_analysis():
    data = {}

    for name in ["M15", "H1"]:
        df = fetch_candles(name)

        check_data_age(name, df)

        data[name] = df

    signal = build_signal(
        data,
        require_h4=False,
    )

    return signal


async def monitor_loop(app: Application):
    global last_alert_key

    logger.info("Автоматический мониторинг запущен")

    while True:
        try:
            await asyncio.sleep(MONITOR_INTERVAL)

            if not monitor_enabled:
                continue

            if alert_chat_id is None:
                logger.warning(
                    "CHAT_ID не задан. Нельзя отправить уведомление."
                )
                continue

            signal = await asyncio.to_thread(monitor_analysis)

            if signal["side"] not in ("BUY", "SELL"):
                continue

            candle_time = signal["candle_time"]

            alert_key = (
                signal["side"],
                str(candle_time),
            )

            # Не отправляем повторный сигнал
            # по одной и той же закрытой свече.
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
                "Ошибка автоматического мониторинга"
            )


# =========================================================
# ПОМОЩЬ
# =========================================================

async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await start_command(update, context)


# =========================================================
# ЗАПУСК И ОСТАНОВКА МОНИТОРИНГА
# =========================================================

async def post_init(app: Application):
    global monitor_task

    monitor_task = asyncio.create_task(
        monitor_loop(app)
    )

    logger.info("GOLD AI PRO успешно запущен")


async def post_shutdown(app: Application):
    global monitor_task

    if monitor_task:
        monitor_task.cancel()

        try:
            await monitor_task
        except asyncio.CancelledError:
            pass

    logger.info("GOLD AI PRO остановлен")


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

    logger.info("Запускаю Telegram polling...")

    app.run_polling(
        drop_pending_updates=True,
        allowed_updates=Update.ALL_TYPES,
    )


if __name__ == "__main__":
    main()
