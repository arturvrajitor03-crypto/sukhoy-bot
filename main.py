Ниже — **бот сигналов для MetaTrader 5**: следит за XAUUSD, ищет импульс на M5, отправляет BUY/SELL и рассчитывает SL и TP1–TP3 по ATR. Он **не открывает сделки**. Для работы 24/7 нужен VPS с запущенным MT5 и подключённым счётом; название золота у брокера может отличаться.

```bash
pip install MetaTrader5 python-telegram-bot pandas
```

Задай переменные `TELEGRAM_BOT_TOKEN` и при необходимости `MT5_SYMBOL` (например, `XAUUSD.a`), затем запусти код на Windows VPS, где открыт и подключён MetaTrader 5:

```python
import os
import json
import asyncio
from pathlib import Path

import MetaTrader5 as mt5
import pandas as pd
from telegram import Update
from telegram.ext import Application, CommandHandler, ContextTypes


TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
SYMBOL = os.getenv("MT5_SYMBOL", "XAUUSD")
STATE_FILE = Path("gold_bot_state.json")

TIMEFRAME = mt5.TIMEFRAME_M5
POLL_SECONDS = 5
ATR_SL_MULTIPLIER = 1.5
MAX_SPREAD_ATR = 0.15


def load_state():
    try:
        state = json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        state = {}

    state.setdefault("watchers", [])
    state.setdefault("last_bar", None)
    state.setdefault("active_signal", None)
    return state


STATE = load_state()


def save_state():
    STATE_FILE.write_text(
        json.dumps(STATE, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def get_market_data():
    rates = mt5.copy_rates_from_pos(SYMBOL, TIMEFRAME, 0, 300)
    tick = mt5.symbol_info_tick(SYMBOL)
    info = mt5.symbol_info(SYMBOL)

    if rates is None or tick is None or info is None:
        raise RuntimeError(f"Нет данных по {SYMBOL}. Проверь символ и подключение MT5.")

    df = pd.DataFrame(rates)

    # Последняя свеча ещё формируется — сигналы считаем только по закрытым.
    df = df.iloc[:-1].copy()
    if len(df) < 220:
        raise RuntimeError("Недостаточно истории котировок в MT5.")

    return df, tick, info


def find_signal(df, tick, info):
    close = df["close"]
    high = df["high"]
    low = df["low"]

    previous_close = close.shift(1)
    true_range = pd.concat(
        [
            high - low,
            (high - previous_close).abs(),
            (low - previous_close).abs(),
        ],
        axis=1,
    ).max(axis=1)

    atr = true_range.rolling(14).mean()
    ema20 = close.ewm(span=20, adjust=False).mean()
    ema50 = close.ewm(span=50, adjust=False).mean()
    ema200 = close.ewm(span=200, adjust=False).mean()

    change = close.diff()
    avg_gain = change.clip(lower=0).ewm(alpha=1 / 14, min_periods=14).mean()
    avg_loss = (-change.clip(upper=0)).ewm(alpha=1 / 14, min_periods=14).mean()
    rs = avg_gain / avg_loss.replace(0, float("nan"))
    rsi = 100 - (100 / (1 + rs))

    bar = df.iloc[-1]
    bar_atr = float(atr.iloc[-1])
    if pd.isna(bar_atr) or bar_atr <= 0:
        return None

    # Пробой диапазона предыдущих 20 закрытых свечей.
    previous_bars = df.iloc[-21:-1]
    previous_high = float(previous_bars["high"].max())
    previous_low = float(previous_bars["low"].min())

    candle_range = float(bar["high"] - bar["low"])
    candle_body = abs(float(bar["close"] - bar["open"]))

    is_impulse = (
        candle_range >= 0.9 * bar_atr
        and candle_body >= 0.6 * bar_atr
    )
    if not is_impulse:
        return None

    spread = float(tick.ask - tick.bid)
    if spread > MAX_SPREAD_ATR * bar_atr:
        return None

    bullish = (
        float(bar["close"]) > previous_high
        and ema20.iloc[-1] > ema50.iloc[-1] > ema200.iloc[-1]
        and 55 <= float(rsi.iloc[-1]) <= 75
    )
    bearish = (
        float(bar["close"]) < previous_low
        and ema20.iloc[-1] < ema50.iloc[-1] < ema200.iloc[-1]
        and 25 <= float(rsi.iloc[-1]) <= 45
    )

    if bullish:
        direction = "BUY"
        entry = float(tick.ask)
        sl = entry - ATR_SL_MULTIPLIER * bar_atr
        risk = entry - sl
    elif bearish:
        direction = "SELL"
        entry = float(tick.bid)
        sl = entry + ATR_SL_MULTIPLIER * bar_atr
        risk = sl - entry
    else:
        return None

    digits = info.digits
    return {
        "direction": direction,
        "entry": round(entry, digits),
        "sl": round(sl, digits),
        "tp1": round(entry + risk if direction == "BUY" else entry - risk, digits),
        "tp2": round(entry + 2 * risk if direction == "BUY" else entry - 2 * risk, digits),
        "tp3": round(entry + 3 * risk if direction == "BUY" else entry - 3 * risk, digits),
        "hit": [],
        "bar_time": str(int(bar["time"])),
    }


def signal_message(signal):
    return (
        f"{'🟢 BUY' if signal['direction'] == 'BUY' else '🔴 SELL'} — импульсный сигнал по {SYMBOL}\n"
        f"Вход: {signal['entry']}\n"
        f"Стоп-лосс: {signal['sl']}\n"
        f"TP1: {signal['tp1']}\n"
        f"TP2: {signal['tp2']}\n"
        f"TP3: {signal['tp3']}\n"
        f"Таймфрейм: M5"
    )


async def notify_watchers(app, text):
    for chat_id in list(STATE["watchers"]):
        try:
            await app.bot.send_message(chat_id=int(chat_id), text=text)
        except Exception as error:
            print(f"Не удалось отправить сообщение в чат {chat_id}: {error}")


async def monitor(app):
    while True:
        try:
            df, tick, info = await asyncio.to_thread(get_market_data)

            active = STATE["active_signal"]
            if active:
                price = float(tick.bid if active["direction"] == "BUY" else tick.ask)

                # При одновременном пересечении уровней сначала считаем стоп.
                stopped = (
                    price <= active["sl"] if active["direction"] == "BUY"
                    else price >= active["sl"]
                )
                if stopped:
                    await notify_watchers(app, f"❌ {SYMBOL}: достигнут SL {active['sl']}. Сигнал закрыт.")
                    STATE["active_signal"] = None
                    save_state()
                else:
                    for number in (1, 2, 3):
                        key = f"tp{number}"
                        reached = (
                            price >= active[key] if active["direction"] == "BUY"
                            else price <= active[key]
                        )
                        if reached and number not in active["hit"]:
                            active["hit"].append(number)
                            await notify_watchers(app, f"✅ {SYMBOL}: достигнут TP{number} — {active[key]}.")
                            if number == 3:
                                await notify_watchers(app, "Сигнал завершён: достигнут TP3.")
                                STATE["active_signal"] = None
                            save_state()

            if STATE["active_signal"] is None:
                bar_time = str(int(df.iloc[-1]["time"]))
                if bar_time != STATE["last_bar"]:
                    STATE["last_bar"] = bar_time
                    signal = find_signal(df, tick, info)

                    if signal:
                        STATE["active_signal"] = signal
                        save_state()
                        await notify_watchers(app, signal_message(signal))
                    else:
                        save_state()

        except asyncio.CancelledError:
            raise
        except Exception as error:
            print(f"Ошибка мониторинга: {error}")

        await asyncio.sleep(POLL_SECONDS)


async def start_monitor(app):
    app.bot_data["monitor_task"] = asyncio.create_task(monitor(app))


async def stop_monitor(app):
    task = app.bot_data.get("monitor_task")
    if task:
        task.cancel()


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "Слежение за золотом: /watch — включить, /stop — выключить, /status — статус."
    )


async def watch(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = str(update.effective_chat.id)
    if chat_id not in STATE["watchers"]:
        STATE["watchers"].append(chat_id)
        save_state()
    await update.message.reply_text(f"Слежение за {SYMBOL} включено.")


async def stop(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = str(update.effective_chat.id)
    if chat_id in STATE["watchers"]:
        STATE["watchers"].remove(chat_id)
        save_state()
    await update.message.reply_text("Слежение выключено.")


async def status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    active = STATE["active_signal"]
    if active:
        text = (
            f"Активный сигнал: {active['direction']} {SYMBOL}\n"
            f"Вход: {active['entry']} | SL: {active['sl']}\n"
            f"TP1: {active['tp1']} | TP2: {active['tp2']} | TP3: {active['tp3']}"
        )
    else:
        text = f"Активного сигнала по {SYMBOL} сейчас нет."
    await update.message.reply_text(text)


def main():
    if not TOKEN:
        raise RuntimeError("Задай переменную TELEGRAM_BOT_TOKEN.")

    if not mt5.initialize():
        raise RuntimeError(f"MT5 не подключился: {mt5.last_error()}")

    if not mt5.symbol_select(SYMBOL, True):
        mt5.shutdown()
        raise RuntimeError(f"Символ {SYMBOL} не найден в MT5.")

    app = (
        Application.builder()
        .token(TOKEN)
        .post_init(start_monitor)
        .post_shutdown(stop_monitor)
        .build()
    )

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("watch", watch))
    app.add_handler(CommandHandler("stop", stop))
    app.add_handler(CommandHandler("status", status))

    try:
        app.run_polling()
    finally:
        mt5.shutdown()


if __name__ == "__main__":
    main()
```

Правила входа и уровни TP/SL здесь основаны на технических фильтрах, а не на гарантированном прогнозе. Для новостных сигналов нужен отдельный надёжный календарь/API — этот код анализирует только котировки MT5.
