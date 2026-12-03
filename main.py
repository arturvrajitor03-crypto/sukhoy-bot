# GOLD SNIPER PRO — Telegram-бот сигналов по золоту M15
# Все сообщения бота — на русском языке.
#
# Установка:
# pip install python-telegram-bot==21.10 requests pandas
#
# В Secrets / переменных окружения добавь BOT_TOKEN со значением
# токена от @BotFather. Не публикуй токен.
#
# Необязательно: SYMBOL и CATEGORY — точный инструмент Bybit.
# Например, SYMBOL=XAUTUSDT и CATEGORY=spot.
#
# Запуск: python main.py
#
# Бот только анализирует рынок и отправляет сигналы.
# Он НЕ открывает сделки и НЕ гарантирует прибыль.

import os
import time
import asyncio
import logging
import requests
import pandas as pd

from telegram import Update
from telegram.ext import Application, CommandHandler, ContextTypes

# ---------------- НАСТРОЙКИ ----------------

ТОКЕН = os.getenv("BOT_TOKEN", "").strip()
BYBIT = "https://api.bybit.com"

СИМВОЛ_ПОЛЬЗОВАТЕЛЯ = os.getenv("SYMBOL", "").strip().upper()
КАТЕГОРИЯ_ПОЛЬЗОВАТЕЛЯ = os.getenv("CATEGORY", "").strip().lower()

ИНТЕРВАЛ = "15"              # 15-минутные свечи
ПРОВЕРКА_СЕКУНД = 20         # как часто проверять, закрылась ли свеча
МИНИМАЛЬНЫЙ_БАЛЛ = 7         # строгий фильтр сигналов
ПАУЗА_СВЕЧЕЙ = 3             # минимум 3 свечи между сигналами
МНОЖИТЕЛЬ_СТОПА = 1.5        # Stop Loss = ATR x 1.5
ЦЕЛИ_R = (1, 2, 3)           # три цели: 1R, 2R, 3R

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s"
)
журнал = logging.getLogger("GOLD-SNIPER")

HTTP = requests.Session()
HTTP.headers.update({"User-Agent": "GoldSniperPro-RU/1.0"})

РЫНОК = None
ПОДПИСЧИКИ = set()
БОТ_ВКЛЮЧЕН = True
ПОСЛЕДНЯЯ_СВЕЧА = None
ПОСЛЕДНИЙ_СИГНАЛ = None


# ---------------- ПОДКЛЮЧЕНИЕ К BYBIT ----------------

def запрос_bybit(путь, параметры):
    ответ = HTTP.get(BYBIT + путь, params=параметры, timeout=15)
    ответ.raise_for_status()
    данные = ответ.json()
    if данные.get("retCode") != 0:
        raise RuntimeError(данные.get("retMsg", "Ошибка Bybit"))
    return данные.get("result", {})


def найти_рынок():
    if СИМВОЛ_ПОЛЬЗОВАТЕЛЯ:
        категории = (
            [КАТЕГОРИЯ_ПОЛЬЗОВАТЕЛЯ]
            if КАТЕГОРИЯ_ПОЛЬЗОВАТЕЛЯ else ["linear", "spot"]
        )
        варианты = [
            (категория, СИМВОЛ_ПОЛЬЗОВАТЕЛЯ)
            for категория in категории if категория
        ]
    else:
        варианты = [
            ("linear", "XAUUSDT"),
            ("spot", "XAUUSDT"),
            ("linear", "XAUTUSDT"),
            ("spot", "XAUTUSDT"),
        ]

    for категория, символ in варианты:
        результат = запрос_bybit(
            "/v5/market/instruments-info",
            {"category": категория, "symbol": символ}
        )
        for инструмент in результат.get("list", []):
            if (
                инструмент.get("symbol") == символ
                and инструмент.get("status") == "Trading"
            ):
                журнал.warning(
                    "Выбран инструмент %s (%s). Сверь его с инструментом "
                    "золота в своём приложении Bybit.",
                    символ, категория
                )
                return категория, символ

    raise RuntimeError(
        "Инструмент золота не найден. Проверь точное имя в Bybit. "
        "Задай SYMBOL и CATEGORY в Secrets."
    )


def получить_свечи(категория, символ, интервал, лимит=300):
    результат = запрос_bybit(
        "/v5/market/kline",
        {
            "category": категория,
            "symbol": символ,
            "interval": интервал,
            "limit": лимит
        }
    )
    строки = результат.get("list", [])
    if not строки:
        raise RuntimeError("Bybit не вернул свечи.")

    df = pd.DataFrame(
        строки,
        columns=[
            "время", "открытие", "максимум", "минимум",
            "закрытие", "объём", "оборот"
        ]
    )

    for колонка in [
        "открытие", "максимум", "минимум",
        "закрытие", "объём", "оборот"
    ]:
        df[колонка] = pd.to_numeric(df[колонка], errors="coerce")

    df["время"] = pd.to_numeric(df["время"], errors="coerce")
    df = df.dropna()
    df["время"] = df["время"].astype("int64")
    df = df.sort_values("время").drop_duplicates("время").reset_index(drop=True)

    # Не анализируем незакрытую свечу.
    сейчас = int(time.time() * 1000)
    длительность = int(интервал) * 60_000
    df = df[df["время"] + длительность <= сейчас].copy()

    if len(df) < 220:
        raise RuntimeError(f"Мало закрытых свечей: {len(df)}")
    return df.reset_index(drop=True)


# ---------------- ИНДИКАТОРЫ ----------------

def индикаторы(df):
    df = df.copy()
    close = df["закрытие"]
    high = df["максимум"]
    low = df["минимум"]

    df["EMA20"] = close.ewm(span=20, adjust=False).mean()
    df["EMA50"] = close.ewm(span=50, adjust=False).mean()
    df["EMA200"] = close.ewm(span=200, adjust=False).mean()

    delta = close.diff()
    gain = delta.clip(lower=0)
    loss = -delta.clip(upper=0)
    avg_gain = gain.ewm(alpha=1/14, adjust=False, min_periods=14).mean()
    avg_loss = loss.ewm(alpha=1/14, adjust=False, min_periods=14).mean()
    rs = avg_gain / avg_loss.replace(0, float("nan"))
    df["RSI"] = (100 - 100 / (1 + rs)).fillna(50)

    prev_close = close.shift(1)
    tr = pd.concat([
        high - low,
        (high - prev_close).abs(),
        (low - prev_close).abs()
    ], axis=1).max(axis=1)
    df["ATR"] = tr.ewm(alpha=1/14, adjust=False, min_periods=14).mean()

    up = high.diff()
    down = -low.diff()
    plus_dm = up.where((up > down) & (up > 0), 0)
    minus_dm = down.where((down > up) & (down > 0), 0)
    atr_safe = df["ATR"].replace(0, float("nan"))
    plus_di = 100 * plus_dm.ewm(alpha=1/14, adjust=False).mean() / atr_safe
    minus_di = 100 * minus_dm.ewm(alpha=1/14, adjust=False).mean() / atr_safe
    dx = 100 * (plus_di - minus_di).abs() / (
        plus_di + minus_di
    ).replace(0, float("nan"))
    df["ADX"] = dx.ewm(alpha=1/14, adjust=False).mean().fillna(0)
    df["PLUS_DI"] = plus_di.fillna(0)
    df["MINUS_DI"] = minus_di.fillna(0)

    ema12 = close.ewm(span=12, adjust=False).mean()
    ema26 = close.ewm(span=26, adjust=False).mean()
    df["MACD"] = ema12 - ema26
    df["MACD_SIGNAL"] = df["MACD"].ewm(span=9, adjust=False).mean()

    # VWAP приблизительный: рассчитан по свечным данным Bybit.
    volume_sum = df["объём"].rolling(96, min_periods=20).sum()
    turnover_sum = df["оборот"].rolling(96, min_periods=20).sum()
    df["VWAP"] = turnover_sum / volume_sum.replace(0, float("nan"))
    df["СРЕДНИЙ_ОБЪЁМ"] = df["объём"].rolling(20).mean()
    df["ОБЪЁМ_ОТНОСИТЕЛЬНО"] = (
        df["объём"] / df["СРЕДНИЙ_ОБЪЁМ"].replace(0, float("nan"))
    )
    return df


# ---------------- СВЕЧНЫЕ ФОРМАЦИИ ----------------

def свечной_сигнал(row, prev):
    body = abs(row["закрытие"] - row["открытие"])
    full_range = max(row["максимум"] - row["минимум"], 1e-12)
    lower_wick = min(row["открытие"], row["закрытие"]) - row["минимум"]
    upper_wick = row["максимум"] - max(row["открытие"], row["закрытие"])

    bullish_engulf = (
        prev["закрытие"] < prev["открытие"]
        and row["закрытие"] > row["открытие"]
        and row["открытие"] <= prev["закрытие"]
        and row["закрытие"] >= prev["открытие"]
    )
    bearish_engulf = (
        prev["закрытие"] > prev["открытие"]
        and row["закрытие"] < row["открытие"]
        and row["открытие"] >= prev["закрытие"]
        and row["закрытие"] <= prev["открытие"]
    )
    bullish_pin = (
        lower_wick >= max(body * 2, full_range * 0.45)
        and row["закрытие"] > row["открытие"]
    )
    bearish_pin = (
        upper_wick >= max(body * 2, full_range * 0.45)
        and row["закрытие"] < row["открытие"]
    )
    return bullish_engulf or bullish_pin, bearish_engulf or bearish_pin


# ---------------- ПОИСК СИГНАЛА ----------------

def анализ_рынка():
    category, symbol = РЫНОК
    m15 = индикаторы(получить_свечи(category, symbol, "15"))
    h1 = индикаторы(получить_свечи(category, symbol, "60"))

    row = m15.iloc[-1]
    prev = m15.iloc[-2]
    hrow = h1.iloc[-1]

    price = float(row["закрытие"])
    atr = float(row["ATR"])
    rsi = float(row["RSI"])
    adx = float(row["ADX"])

    if pd.isna(atr) or atr <= 0:
        return None
    atr_percent = atr / price
    if not 0.0005 <= atr_percent <= 0.025:
        return None

    h1_up = hrow["EMA50"] > hrow["EMA200"] and hrow["закрытие"] > hrow["EMA50"]
    h1_down = hrow["EMA50"] < hrow["EMA200"] and hrow["закрытие"] < hrow["EMA50"]

    recent = m15.iloc[-12:-2]
    old_high = float(recent["максимум"].max())
    old_low = float(recent["минимум"].min())
    sweep_low = row["минимум"] < old_low and price > old_low
    sweep_high = row["максимум"] > old_high and price < old_high

    structure_up = price > float(m15.iloc[-4:-1]["максимум"].max())
    structure_down = price < float(m15.iloc[-4:-1]["минимум"].min())
    bull_candle, bear_candle = свечной_сигнал(row, prev)

    buy, sell = 0, 0
    buy_reasons, sell_reasons = [], []

    if h1_up:
        buy += 2
        buy_reasons.append("Тренд H1 направлен вверх")
    if h1_down:
        sell += 2
        sell_reasons.append("Тренд H1 направлен вниз")

    if row["EMA20"] > row["EMA50"] and price > row["EMA20"]:
        buy += 1
        buy_reasons.append("EMA20 выше EMA50")
    if row["EMA20"] < row["EMA50"] and price < row["EMA20"]:
        sell += 1
        sell_reasons.append("EMA20 ниже EMA50")

    if 50 < rsi < 72:
        buy += 1
        buy_reasons.append("RSI подтверждает рост")
    if 28 < rsi < 50:
        sell += 1
        sell_reasons.append("RSI подтверждает снижение")

    if row["MACD"] > row["MACD_SIGNAL"]:
        buy += 1
        buy_reasons.append("MACD направлен вверх")
    if row["MACD"] < row["MACD_SIGNAL"]:
        sell += 1
        sell_reasons.append("MACD направлен вниз")

    if adx >= 16 and row["PLUS_DI"] > row["MINUS_DI"]:
        buy += 1
        buy_reasons.append("ADX/DI подтверждает покупателей")
    if adx >= 16 and row["MINUS_DI"] > row["PLUS_DI"]:
        sell += 1
        sell_reasons.append("ADX/DI подтверждает продавцов")

    if pd.notna(row["VWAP"]) and price > row["VWAP"]:
        buy += 1
        buy_reasons.append("Цена выше VWAP")
    if pd.notna(row["VWAP"]) and price < row["VWAP"]:
        sell += 1
        sell_reasons.append("Цена ниже VWAP")

    if pd.notna(row["ОБЪЁМ_ОТНОСИТЕЛЬНО"]):
        if row["ОБЪЁМ_ОТНОСИТЕЛЬНО"] >= 1.2 and price > row["открытие"]:
            buy += 1
            buy_reasons.append("Объём выше среднего")
        elif row["ОБЪЁМ_ОТНОСИТЕЛЬНО"] >= 1.2 and price < row["открытие"]:
            sell += 1
            sell_reasons.append("Объём выше среднего")

    if sweep_low:
        buy += 2
        buy_reasons.append("Снятие ликвидности снизу")
    if sweep_high:
        sell += 2
        sell_reasons.append("Снятие ликвидности сверху")

    if structure_up:
        buy += 1
        buy_reasons.append("Пробой локальной структуры вверх")
    if structure_down:
        sell += 1
        sell_reasons.append("Пробой локальной структуры вниз")

    if bull_candle:
        buy += 1
        buy_reasons.append("Бычья свечная модель")
    if bear_candle:
        sell += 1
        sell_reasons.append("Медвежья свечная модель")

    if buy >= МИНИМАЛЬНЫЙ_БАЛЛ and buy >= sell + 2 and h1_up:
        direction, score, reasons = "ПОКУПКА", buy, buy_reasons
    elif sell >= МИНИМАЛЬНЫЙ_БАЛЛ and sell >= buy + 2 and h1_down:
        direction, score, reasons = "ПРОДАЖА", sell, sell_reasons
    else:
        return None

    risk = atr * МНОЖИТЕЛЬ_СТОПА
    if direction == "ПОКУПКА":
        stop = price - risk
        targets = [price + risk * r for r in ЦЕЛИ_R]
    else:
        stop = price + risk
        targets = [price - risk * r for r in ЦЕЛИ_R]

    return {
        "направление": direction,
        "вход": price,
        "стоп": stop,
        "цели": targets,
        "балл": score,
        "RSI": rsi,
        "ADX": adx,
        "время": int(row["время"]),
        "причины": reasons,
    }


# ---------------- ТЕКСТ СООБЩЕНИЯ ----------------

def цена(x):
    return f"{x:.4f}".rstrip("0").rstrip(".")


def сообщение_сигнала(s):
    emoji = "🟢" if s["направление"] == "ПОКУПКА" else "🔴"
    причины = "\n".join("• " + x for x in s["причины"])
    return (
        f"{emoji} СИГНАЛ: {s['направление']}\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"Инструмент: {РЫНОК[1]}\n"
        "Таймфрейм: 15 минут\n"
        "Фильтр тренда: 1 час\n\n"
        f"🎯 Цена входа: {цена(s['вход'])}\n"
        f"🛑 Стоп-лосс: {цена(s['стоп'])}\n"
        f"🥇 Цель 1: {цена(s['цели'][0])}\n"
        f"🥈 Цель 2: {цена(s['цели'][1])}\n"
        f"🥉 Цель 3: {цена(s['цели'][2])}\n\n"
        f"⭐ Балл системы: {s['балл']}/12\n"
        f"RSI: {s['RSI']:.1f} | ADX: {s['ADX']:.1f}\n\n"
        f"Причины сигнала:\n{причины}\n\n"
        "⚠️ Сигнал не гарантирует прибыль. Проверь цену, спред "
        "и размер риска перед сделкой."
    )


# ---------------- КОМАНДЫ TELEGRAM ----------------

async def старт(update: Update, context: ContextTypes.DEFAULT_TYPE):
    ПОДПИСЧИКИ.add(update.effective_chat.id)
    await update.message.reply_text(
        "🎯 GOLD SNIPER PRO запущен!\n\n"
        "Язык: русский\nРынок: Bybit\nТаймфрейм: 15 минут\n"
        "Сигналы: ПОКУПКА и ПРОДАЖА\nРежим: автоматический\n\n"
        "Команды:\n/status — состояние\n/test — проверить Bybit\n"
        "/stop — остановить сигналы\n/resume — включить сигналы"
    )


async def статус(update: Update, context: ContextTypes.DEFAULT_TYPE):
    market = f"{РЫНОК[1]} ({РЫНОК[0]})" if РЫНОК else "не подключён"
    await update.message.reply_text(
        "📊 СОСТОЯНИЕ БОТА\n"
        f"Работа: {'ВКЛЮЧЕНА' if БОТ_ВКЛЮЧЕН else 'ПАУЗА'}\n"
        f"Инструмент: {market}\nТаймфрейм: 15 минут\n"
        f"Минимальный балл: {МИНИМАЛЬНЫЙ_БАЛЛ}\n"
        "Автоматическое открытие сделок: НЕТ"
    )


async def остановить(update: Update, context: ContextTypes.DEFAULT_TYPE):
    global БОТ_ВКЛЮЧЕН
    БОТ_ВКЛЮЧЕН = False
    await update.message.reply_text("⏸ Сигналы остановлены. Для включения: /resume")


async def включить(update: Update, context: ContextTypes.DEFAULT_TYPE):
    global БОТ_ВКЛЮЧЕН
    БОТ_ВКЛЮЧЕН = True
    await update.message.reply_text("▶️ Автоматические сигналы включены.")


async def тест(update: Update, context: ContextTypes.DEFAULT_TYPE):
    try:
        category, symbol = РЫНОК
        df = await asyncio.to_thread(
            получить_свечи, category, symbol, "15", 230
        )
        last = df.iloc[-1]
        await update.message.reply_text(
            "✅ Связь с Bybit работает.\n"
            f"Инструмент: {symbol}\n"
            f"Последняя закрытая свеча: "
            f"{time.strftime('%Y-%m-%d %H:%M UTC', time.gmtime(last['время']/1000))}\n"
            f"Цена закрытия: {цена(last['закрытие'])}"
        )
    except Exception as error:
        await update.message.reply_text(f"❌ Ошибка проверки Bybit:\n{error}")


# ---------------- АВТОМАТИЧЕСКАЯ ПРОВЕРКА ----------------

async def сканер(app):
    global ПОСЛЕДНЯЯ_СВЕЧА, ПОСЛЕДНИЙ_СИГНАЛ

    while True:
        try:
            if БОТ_ВКЛЮЧЕН and ПОДПИСЧИКИ:
                signal = await asyncio.to_thread(анализ_рынка)
                category, symbol = РЫНОК
                candles = await asyncio.to_thread(
                    получить_свечи, category, symbol, "15", 230
                )
                candle_time = int(candles.iloc[-1]["время"])

                # Каждую закрытую M15-свечу проверяем только один раз.
                if candle_time != ПОСЛЕДНЯЯ_СВЕЧА:
                    ПОСЛЕДНЯЯ_СВЕЧА = candle_time

                    if signal and signal["время"] == candle_time:
                        cooldown = ПАУЗА_СВЕЧЕЙ * 15 * 60 * 1000
                        allowed = (
                            ПОСЛЕДНИЙ_СИГНАЛ is None
                            or candle_time - ПОСЛЕДНИЙ_СИГНАЛ >= cooldown
                        )
                        if allowed:
                            text = сообщение_сигнала(signal)
                            for chat_id in list(ПОДПИСЧИКИ):
                                try:
                                    await app.bot.send_message(
                                        chat_id=chat_id, text=text
                                    )
                                except Exception:
                                    журнал.exception("Ошибка отправки в Telegram")
                            ПОСЛЕДНИЙ_СИГНАЛ = candle_time
                    else:
                        журнал.info("Качественного сигнала нет — ожидание.")
        except Exception:
            журнал.exception("Ошибка анализа рынка")

        await asyncio.sleep(ПРОВЕРКА_СЕКУНД)


async def после_запуска(app):
    global РЫНОК
    РЫНОК = await asyncio.to_thread(найти_рынок)
    журнал.info("Подключён рынок: %s / %s", РЫНОК[0], РЫНОК[1])
    app.bot_data["задача"] = asyncio.create_task(сканер(app))


async def после_остановки(app):
    task = app.bot_data.get("задача")
    if task:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass


# ---------------- ЗАПУСК ----------------

def main():
    if not ТОКЕН:
        raise SystemExit(
            "Не задан BOT_TOKEN. Добавь токен в Secrets / переменные окружения."
        )

    app = (
        Application.builder()
        .token(ТОКЕН)
        .post_init(после_запуска)
        .post_shutdown(после_остановки)
        .build()
    )

    app.add_handler(CommandHandler("start", старт))
    app.add_handler(CommandHandler("status", статус))
    app.add_handler(CommandHandler("test", тест))
    app.add_handler(CommandHandler("stop", остановить))
    app.add_handler(CommandHandler("resume", включить))

    журнал.info("Запуск GOLD SNIPER PRO...")
    app.run_polling()


if __name__ == "__main__":
    main()
