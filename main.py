import os, json, time, logging, asyncio
from datetime import datetime, timezone, timedelta
from pathlib import Path
import requests
import pandas as pd
from telegram import Update, ReplyKeyboardMarkup
from telegram.ext import Application, CommandHandler, MessageHandler, ContextTypes, filters

# ===================== GOLD AI PRO 6.0 =====================
BOT_TOKEN = os.getenv('BOT_TOKEN', '').strip()
OWNER_TELEGRAM_ID = int(os.getenv('OWNER_TELEGRAM_ID', '8131803573'))
SYMBOL = os.getenv('YAHOO_SYMBOL', 'GC=F').strip()
AUTO_SECONDS = int(os.getenv('AUTO_SECONDS', '300'))
TRACK_SECONDS = 60
NEWS_URL = 'https://nfs.faireconomy.media/ff_calendar_thisweek.json'
STATE_FILE = Path(os.getenv('STATE_FILE', 'gold_ai_state.json'))
# Риск-менеджмент — расчётный пример, не размер реального ордера.
DEFAULT_RISK_PERCENT = float(os.getenv('RISK_PERCENT', '1.0'))
ACCOUNT_BALANCE = float(os.getenv('ACCOUNT_BALANCE', '1000'))
# Стандартный ориентир для XAUUSD — 100 унций на 1 лот; проверь спецификацию своего брокера.
GOLD_CONTRACT_SIZE = float(os.getenv('GOLD_CONTRACT_SIZE', '100'))
PIP_SIZE = 0.01  # отображаемое изменение цены в пунктах GOLD; не стандартный pip брокера
MIN_SIGNAL_SCORE = 70

logging.basicConfig(level=logging.INFO, format='%(asctime)s | %(levelname)s | %(message)s')
log = logging.getLogger('GOLD_AI_PRO')
session = requests.Session()
session.headers.update({'User-Agent': 'Mozilla/5.0 GOLD-AI-PRO'})
CACHE, NEWS_CACHE = {}, {'time': 0, 'items': []}
ACTIVE_TRADE, CLOSED_TRADES = None, []
AUTO_ENABLED = True
LAST_AUTO_KEY, LAST_IMPULSE_KEY = None, None
LAST_NEWS_ALERTS, LAST_SETUP_KEY = set(), None

# --------------------- ACCESS / STATE ---------------------
def is_owner(update):
    u, c = update.effective_user, update.effective_chat
    return bool(u and c and c.type == 'private' and u.id == OWNER_TELEGRAM_ID)

async def owner_only(update, context):
    if is_owner(update): return True
    if update.effective_message:
        await update.effective_message.reply_text('🔒 Доступ закрыт. Отправь /id для проверки ID.')
    return False

def load_state():
    global ACTIVE_TRADE, CLOSED_TRADES, AUTO_ENABLED, LAST_AUTO_KEY, LAST_IMPULSE_KEY, LAST_NEWS_ALERTS, LAST_SETUP_KEY
    try:
        d = json.loads(STATE_FILE.read_text(encoding='utf-8'))
        ACTIVE_TRADE = d.get('active_trade')
        CLOSED_TRADES = d.get('closed_trades', [])[-3000:]
        AUTO_ENABLED = d.get('auto_enabled', True)
        LAST_AUTO_KEY = d.get('last_auto_key')
        LAST_IMPULSE_KEY = d.get('last_impulse_key')
        LAST_NEWS_ALERTS = set(d.get('last_news_alerts', []))
        LAST_SETUP_KEY = d.get('last_setup_key')
    except FileNotFoundError: pass
    except Exception: log.exception('Не удалось загрузить состояние')

def save_state():
    d = {'active_trade': ACTIVE_TRADE, 'closed_trades': CLOSED_TRADES[-3000:], 'auto_enabled': AUTO_ENABLED,
         'last_auto_key': LAST_AUTO_KEY, 'last_impulse_key': LAST_IMPULSE_KEY,
         'last_news_alerts': list(LAST_NEWS_ALERTS)[-500:], 'last_setup_key': LAST_SETUP_KEY}
    tmp = Path(str(STATE_FILE) + '.tmp')
    tmp.write_text(json.dumps(d, ensure_ascii=False, indent=2), encoding='utf-8')
    tmp.replace(STATE_FILE)

async def send_owner(context, message):
    try: await context.bot.send_message(chat_id=OWNER_TELEGRAM_ID, text=message)
    except Exception: log.exception('Не удалось отправить сообщение владельцу')

def keyboard():
    return ReplyKeyboardMarkup([
        ['📡 СИГНАЛ', '📊 АНАЛИЗ'], ['🎯 МОЯ СДЕЛКА', '💰 СТАТИСТИКА'],
        ['📰 НОВОСТИ', '⚡ ИМПУЛЬС'], ['🧲 УРОВНИ / ЛОЖНЫЙ ПРОБОЙ', '🛡 РИСК'],
        ['🟢 АВТО ВКЛ', '🔕 АВТО ВЫКЛ'], ['ℹ️ СТАТУС', '📜 ИСТОРИЯ'], ['❓ ПОМОЩЬ']
    ], resize_keyboard=True)

# --------------------- MARKET DATA ---------------------
def get_candles(interval='5m', period='5d'):
    key, now = (interval, period), time.time()
    if key in CACHE and now - CACHE[key]['time'] < 35: return CACHE[key]['df'].copy()
    url = f'https://query1.finance.yahoo.com/v8/finance/chart/{SYMBOL}'
    r = session.get(url, params={'interval': interval, 'range': period}, timeout=20)
    r.raise_for_status()
    payload = r.json().get('chart', {})
    if payload.get('error') or not payload.get('result'): raise ValueError('Yahoo Finance не вернул котировки')
    data = payload['result'][0]
    q = data['indicators']['quote'][0]
    df = pd.DataFrame({'time': pd.to_datetime(data['timestamp'], unit='s', utc=True),
                       'open': q['open'], 'high': q['high'], 'low': q['low'], 'close': q['close']})
    df = df.dropna().reset_index(drop=True)
    # Yahoo обычно включает текущую незакрытую свечу — исключаем её.
    if len(df) > 2: df = df.iloc[:-1].copy()
    if len(df) < 60: raise ValueError(f'Мало свечей для анализа: {len(df)}')
    CACHE[key] = {'time': now, 'df': df.copy()}
    return df

def get_tf(tf):
    if tf == 'M5': return get_candles('5m', '5d')
    if tf == 'M15': return get_candles('15m', '1mo')
    if tf == 'H1': return get_candles('60m', '6mo')
    if tf == 'H4':
        d = get_candles('60m', '6mo').set_index('time').resample('4h').agg({'open':'first','high':'max','low':'min','close':'last'}).dropna().reset_index()
        return d.iloc[:-1].copy() if len(d) > 2 else d
    raise ValueError('Неизвестный таймфрейм')

def indicators(df):
    d = df.copy(); c = d.close
    for n in (20, 50, 200): d[f'ema{n}'] = c.ewm(span=n, adjust=False).mean()
    delta = c.diff(); gain = delta.clip(lower=0).ewm(alpha=1/14, adjust=False).mean()
    loss = (-delta.clip(upper=0)).ewm(alpha=1/14, adjust=False).mean()
    d['rsi'] = 100 - 100/(1 + gain/loss.replace(0, 1e-10))
    macd = c.ewm(span=12, adjust=False).mean() - c.ewm(span=26, adjust=False).mean()
    d['macd'], d['macd_signal'] = macd, macd.ewm(span=9, adjust=False).mean()
    prev = c.shift(1)
    tr = pd.concat([d.high-d.low, (d.high-prev).abs(), (d.low-prev).abs()], axis=1).max(axis=1)
    d['atr'] = tr.ewm(alpha=1/14, adjust=False).mean()
    return d

def score_tf(tf):
    d = indicators(get_tf(tf)); x = d.iloc[-1]; score = 0; reasons=[]
    checks = [(x.ema20>x.ema50,'EMA20 выше EMA50','EMA20 ниже EMA50'),
              (x.ema50>x.ema200,'EMA50 выше EMA200','EMA50 ниже EMA200'),
              (x.close>x.ema20,'Цена выше EMA20','Цена ниже EMA20'),
              (x.macd>x.macd_signal,'MACD вверх','MACD вниз')]
    for ok, yes, no in checks: score += 1 if ok else -1; reasons.append(yes if ok else no)
    if x.rsi >= 55: score += 1; reasons.append(f'RSI {x.rsi:.1f}: бычий')
    elif x.rsi <= 45: score -= 1; reasons.append(f'RSI {x.rsi:.1f}: медвежий')
    else: reasons.append(f'RSI {x.rsi:.1f}: нейтральный')
    prev = d.iloc[-21:-1]
    if x.close > prev.high.max(): score += 1; reasons.append('Пробой локального максимума')
    elif x.close < prev.low.min(): score -= 1; reasons.append('Пробой локального минимума')
    return {'score':score,'price':float(x.close),'atr':float(x.atr),'rsi':float(x.rsi),'time':x.time.isoformat(),'reasons':reasons}

# --------------------- SETUP / FALSE BREAKOUT ---------------------
def detect_levels():
    d = get_candles('15m','1mo'); x=d.iloc[-1]; prior=d.iloc[-21:-1]
    resistance=float(prior.high.max()); support=float(prior.low.min())
    # Возврат внутрь диапазона после прокола предыдущего экстремума — возможный ложный пробой.
    false_up = float(x.high)>resistance and float(x.close)<resistance
    false_down = float(x.low)<support and float(x.close)>support
    if false_up: status='⚠️ Возможный ложный пробой ВВЕРХ — цена вернулась под сопротивление.'
    elif false_down: status='⚠️ Возможный ложный пробой ВНИЗ — цена вернулась над поддержкой.'
    else: status='Явного ложного пробоя на последней закрытой M15-свече нет.'
    return {'support':support,'resistance':resistance,'status':status,'price':float(x.close),'time':x.time}

def analyze_market():
    frames={tf:score_tf(tf) for tf in ('M5','M15','H1','H4')}
    weights={'M5':1,'M15':2,'H1':1.5,'H4':1}
    weighted=sum(frames[k]['score']*v for k,v in weights.items())
    # Перевод оценки в понятную шкалу 0–100 с учётом согласованности ТФ.
    raw=sum(max(-6,min(6,frames[k]['score']))*weights[k] for k in weights)
    strength=max(0,min(100,round((raw+33)/66*100)))
    up=sum(frames[k]['score']>0 for k in frames); down=sum(frames[k]['score']<0 for k in frames)
    m5,m15,h1,h4=(frames[k] for k in ('M5','M15','H1','H4'))
    side='WAIT'
    if strength>=MIN_SIGNAL_SCORE and up==4 and m15['rsi']<75: side='BUY'
    elif strength<=30 and down==4 and m15['rsi']>25: side='SELL'
    # Сила направленного SELL также оценивается симметрично.
    elif raw <= -13 and down==4 and m15['rsi']>25: side='SELL'
    elif raw >= 13 and up==4 and m15['rsi']<75: side='BUY'
    latest=max(datetime.fromisoformat(v['time']) for v in frames.values())
    age=max(0,int((datetime.now(timezone.utc)-latest).total_seconds()/60))
    if age>45: side='WAIT'
    entry=m5['price']; atr=max(m5['atr'],0.01); sl=tp1=tp2=tp3=None
    if side=='BUY':
        sl=entry-1.5*atr; risk=entry-sl; tp1=entry+risk; tp2=entry+1.8*risk; tp3=entry+2.5*risk
    elif side=='SELL':
        sl=entry+1.5*atr; risk=sl-entry; tp1=entry-risk; tp2=entry-1.8*risk; tp3=entry-2.5*risk
    levels=detect_levels()
    key=f"{side}-{m15['time']}-{m5['time']}"
    return {'side':side,'frames':frames,'raw':weighted,'strength':strength,'entry':entry,'sl':sl,'tp1':tp1,'tp2':tp2,'tp3':tp3,
            'age':age,'key':key,'now':datetime.now(timezone.utc).strftime('%d.%m.%Y %H:%M UTC'),'levels':levels}

def risk_text(balance=None, risk_pct=None, setup=None):
    balance = ACCOUNT_BALANCE if balance is None else balance
    risk_pct = DEFAULT_RISK_PERCENT if risk_pct is None else risk_pct
    cash=balance*risk_pct/100
    lot_line='Лот: сначала получи сигнал BUY/SELL, чтобы рассчитать расстояние до SL.'
    if setup and setup.get('side') in ('BUY','SELL') and setup.get('sl') is not None:
        distance=abs(float(setup['entry'])-float(setup['sl']))
        lots=cash/(distance*GOLD_CONTRACT_SIZE) if distance>0 and GOLD_CONTRACT_SIZE>0 else 0
        lot_line=(f'Расстояние до SL: {distance:.2f} USD\n'
                  f'Ориентир объёма: {lots:.3f} лота при контракте {GOLD_CONTRACT_SIZE:g} унций/лот.')
    return ('🛡 GOLD AI PRO — РАСЧЁТ РИСКА\n━━━━━━━━━━━━━━━━━━\n'
            f'Баланс для примера: ${balance:,.2f}\nРиск: {risk_pct:.2f}%\n'
            f'Сумма риска: ${cash:,.2f}\n{lot_line}\n\n'
            '⚠️ Расчёт лота — ориентировочный. Проверь размер контракта, стоимость пункта, валюту счёта, плечо и минимальный шаг лота у своего брокера. Не используй расчёт без проверки.')

def format_signal(x):
    """Короткий VIP-формат: только главное, без лишних объяснений."""
    labels = {
        'BUY': ('🟢 BUY', 'ПОКУПКА'),
        'SELL': ('🔴 SELL', 'ПРОДАЖА'),
        'WAIT': ('🟡 WAIT', 'ОЖИДАНИЕ'),
    }
    signal, meaning = labels[x['side']]
    lines = [
        '🥇 GOLD AI PRO — VIP SIGNAL',
        '━━━━━━━━━━━━━━━━━━',
        f'{signal} — {meaning}',
        '━━━━━━━━━━━━━━━━━━',
        f"📍 ЦЕНА / ВХОД: {x['entry']:.2f}",
        f"⚡ СИЛА СИГНАЛА: {x['strength']}/100",
        f"📊 ТРЕНД: {'ВВЕРХ' if x['raw'] > 0 else 'ВНИЗ' if x['raw'] < 0 else 'НЕЙТРАЛЬНЫЙ'}",
        '⏱ ТАЙМФРЕЙМ: M5 · M15 · H1 · H4',
    ]
    if x['side'] in ('BUY', 'SELL'):
        risk = abs(x['entry'] - x['sl'])
        lines += [
            '',
            f"🛡 STOP LOSS: {x['sl']:.2f}",
            f"🎯 TAKE PROFIT 1: {x['tp1']:.2f}",
            f"🎯 TAKE PROFIT 2: {x['tp2']:.2f}",
            f"🏆 TAKE PROFIT 3: {x['tp3']:.2f}",
            f"📐 РИСК / ПРИБЫЛЬ: 1:{(abs(x['tp1']-x['entry'])/risk if risk else 0):.1f}",
        ]
    else:
        lines += ['', '⏸ НЕТ ПОДТВЕРЖДЕНИЯ — НЕ ВХОДИТЬ.']
        if x['age'] > 45:
            lines += ['⚠️ ДАННЫЕ УСТАРЕЛИ — дождись обновления котировок.']
    lines += [
        '',
        f"🕒 ОБНОВЛЕНО: {x['now']}",
        f"📡 СВЕЖЕСТЬ ДАННЫХ: {x['age']} мин.",
        '⚠️ GC=F — фьючерсный ориентир, цена может отличаться от XAUUSD у брокера.',
    ]
    return '\n'.join(lines)

def analysis_text(x):
    lines=['📊 GOLD AI PRO — ПОЛНЫЙ АНАЛИЗ','━━━━━━━━━━━━━━━━━━']
    for tf,v in x['frames'].items(): lines += ['',f"{tf} | оценка {v['score']:+d} | цена {v['price']:.2f}",*['• '+r for r in v['reasons']]]
    lines += ['',f"Итоговая сила: {x['strength']}/100",'Направление: '+x['side']]
    return '\n'.join(lines)

def levels_text(v):
    return ('🧲 УРОВНИ И ЛОЖНЫЕ ПРОБОИ\n━━━━━━━━━━━━━━━━━━\n'
            f"Цена M15: {v['price']:.2f}\nПоддержка: {v['support']:.2f}\nСопротивление: {v['resistance']:.2f}\n\n{v['status']}\n\nУровни рассчитаны по недавним свечам и могут измениться.")

# --------------------- NEWS ---------------------
def get_news():
    if time.time()-NEWS_CACHE['time']<240 and NEWS_CACHE['items']: return NEWS_CACHE['items']
    r=session.get(NEWS_URL,timeout=20); r.raise_for_status(); items=[]
    for item in r.json() if isinstance(r.json(),list) else []:
        if str(item.get('country','')).upper()!='USD' or str(item.get('impact','')).lower()!='high': continue
        try:
            dt=datetime.fromisoformat(str(item.get('date','')).replace('Z','+00:00'))
            if dt.tzinfo is None: dt=dt.replace(tzinfo=timezone.utc)
        except Exception: continue
        items.append({'time':dt.astimezone(timezone.utc),'title':item.get('title','Новость USD'),
                      'forecast':item.get('forecast','—'),'previous':item.get('previous','—')})
    NEWS_CACHE.update({'time':time.time(),'items':items}); return items

def news_text():
    now=datetime.now(timezone.utc); upcoming=[n for n in get_news() if -15<=(n['time']-now).total_seconds()/60<=1440]
    lines=['📰 GOLD AI PRO — ВАЖНЫЕ НОВОСТИ USD','━━━━━━━━━━━━━━━━━━']
    if not upcoming: lines.append('Важных новостей USD на ближайшие 24 часа не найдено.')
    for n in sorted(upcoming,key=lambda z:z['time'])[:12]:
        mins=int((n['time']-now).total_seconds()/60); when='УЖЕ ВЫШЛА' if mins<0 else f'через {mins} мин.'
        lines += ['',f"🇺🇸 {n['title']}",f"⏰ {n['time'].strftime('%d.%m.%Y %H:%M UTC')} — {when}",f"Прогноз: {n['forecast']} | Предыдущее: {n['previous']}",
                  'Возможна повышенная волатильность золота.']
    lines += ['', '❗ Направление реакции заранее неизвестно. Смотри фактические данные и движение цены. Новость не является сигналом.']
    return '\n'.join(lines)

# --------------------- IMPULSE ---------------------
def detect_impulse():
    df=get_candles('5m','5d'); base=df.iloc[:-1].copy(); x=df.iloc[-1]
    prev=base.close.shift(1); tr=pd.concat([base.high-base.low,(base.high-prev).abs(),(base.low-prev).abs()],axis=1).max(axis=1)
    atr=float(tr.ewm(alpha=1/14,adjust=False).mean().iloc[-1]); body=abs(float(x.close)-float(x.open)); rng=float(x.high-x.low)
    if atr<=0 or rng<1.6*atr or body<atr or body/rng<0.6: return None
    return {'direction':'ВВЕРХ 🟢' if x.close>x.open else 'ВНИЗ 🔴','open':float(x.open),'close':float(x.close),
            'range_atr':rng/atr,'body_atr':body/atr,'key':x.time.isoformat()}

def impulse_text(x):
    if not x: return '⚡ BIG IMPULSE\n━━━━━━━━━━━━━━━━━━\nСильный импульс на последней закрытой M5-свече не обнаружен.'
    return ('⚡ GOLD AI PRO — БОЛЬШОЙ ИМПУЛЬС\n━━━━━━━━━━━━━━━━━━\n'
            f"Направление: {x['direction']}\nЦена: {x['open']:.2f} → {x['close']:.2f}\n"
            f"Диапазон: {x['range_atr']:.2f} ATR\nТело: {x['body_atr']:.2f} ATR\n\n"
            '⚠️ Не преследуй свечу после резкого движения. Это предупреждение, а не BUY/SELL.')

# --------------------- VIRTUAL TRADE / STATS ---------------------
def create_trade(x):
    global ACTIVE_TRADE
    if ACTIVE_TRADE or x['side'] not in ('BUY','SELL'): return False
    ACTIVE_TRADE={'side':x['side'],'entry':x['entry'],'sl':x['sl'],'tp1':x['tp1'],'tp2':x['tp2'],'tp3':x['tp3'],
                  'hit_tp1':False,'hit_tp2':False,'created_at':datetime.now(timezone.utc).isoformat(),'last_candle':None}
    save_state(); return True

def trade_text():
    if not ACTIVE_TRADE: return '📭 Активной виртуальной сделки нет.'
    t=ACTIVE_TRADE
    return (f"🎯 ВИРТУАЛЬНАЯ СДЕЛКА {t['side']}\nВход: {t['entry']:.2f}\nSL: {t['sl']:.2f}\n"
            f"TP1: {t['tp1']:.2f} {'✅' if t['hit_tp1'] else '⏳'}\nTP2: {t['tp2']:.2f} {'✅' if t['hit_tp2'] else '⏳'}\nTP3: {t['tp3']:.2f} ⏳")

def close_trade(price,reason):
    global ACTIVE_TRADE
    if not ACTIVE_TRADE:return None
    t=dict(ACTIVE_TRADE); direction=1 if t['side']=='BUY' else -1
    pts=round((price-t['entry'])*direction/PIP_SIZE,1)
    rec={'side':t['side'],'entry':t['entry'],'exit':price,'points':pts,'reason':reason,'closed_at':datetime.now(timezone.utc).isoformat()}
    CLOSED_TRADES.append(rec); ACTIVE_TRADE=None; save_state(); return rec

def stats_text():
    now=datetime.now(timezone.utc); groups=[('24 ЧАСА',[t for t in CLOSED_TRADES if now-datetime.fromisoformat(t['closed_at'])<=timedelta(hours=24)]),
        ('7 ДНЕЙ',[t for t in CLOSED_TRADES if now-datetime.fromisoformat(t['closed_at'])<=timedelta(days=7)]),('ВСЁ ВРЕМЯ',CLOSED_TRADES)]
    out=['💰 GOLD AI PRO — СТАТИСТИКА','━━━━━━━━━━━━━━━━━━']
    for name,arr in groups:
        wins=sum(t['points']>0 for t in arr); losses=sum(t['points']<0 for t in arr); total=len(arr)
        out += ['',name,f'Сделок: {total}',f'Плюс: {wins} | Минус: {losses}',f"Успешность: {wins/total*100:.1f}%" if total else 'Успешность: нет данных',f"Итог: {sum(t['points'] for t in arr):+.1f} пунктов"]
    out += ['', 'Статистика относится только к виртуальным сделкам по ориентиру Yahoo.']
    return '\n'.join(out)

def history_text():
    if not CLOSED_TRADES:return 'История пока пустая.'
    out=['📜 ПОСЛЕДНИЕ 15 СДЕЛОК','━━━━━━━━━━━━━━━━━━']
    for t in CLOSED_TRADES[-15:][::-1]: out.append(f"{t['side']} | {t['points']:+.1f} пунктов | {t['reason']} | {t['entry']:.2f} → {t['exit']:.2f}")
    return '\n'.join(out)

async def trade_tracker(context):
    global ACTIVE_TRADE
    t=ACTIVE_TRADE
    if not t:return
    try:
        df=await asyncio.to_thread(get_candles,'5m','5d'); c=df.iloc[-1]; stamp=c.time.isoformat()
        if stamp==t.get('last_candle'):return
        hi,lo=float(c.high),float(c.low)
        if t['side']=='BUY': stop=lo<=t['sl']; hits=[hi>=t['tp1'],hi>=t['tp2'],hi>=t['tp3']]
        else: stop=hi>=t['sl']; hits=[lo<=t['tp1'],lo<=t['tp2'],lo<=t['tp3']]
        t['last_candle']=stamp
        # Если одна свеча задела и SL, и TP, считаем консервативно, что первым был SL.
        if stop:
            rec=close_trade(t['sl'],'STOP LOSS'); await send_owner(context,f"🛑 STOP LOSS\n{rec['side']} | {rec['points']:+.1f} пунктов\nВиртуальное закрытие: {rec['exit']:.2f}"); return
        for i in (0,1):
            flag=f'hit_tp{i+1}'
            if hits[i] and not t[flag]:
                t[flag]=True; save_state(); await send_owner(context,f"✅ TP{i+1} ДОСТИГНУТ: {t[f'tp{i+1}']:.2f}\n"+trade_text())
        if hits[2]:
            rec=close_trade(t['tp3'],'TAKE PROFIT 3'); await send_owner(context,f"🏆 TP3 ДОСТИГНУТ\nРезультат: {rec['points']:+.1f} пунктов")
        else: save_state()
    except Exception: log.exception('Ошибка сопровождения сделки')

# --------------------- TELEGRAM HANDLERS ---------------------
async def cmd_id(update,context): await update.effective_message.reply_text(f'Telegram ID: {update.effective_user.id}\nID владельца в настройках: {OWNER_TELEGRAM_ID}')
async def cmd_start(update,context):
    if not await owner_only(update,context):return
    await update.effective_message.reply_text('🥇 GOLD AI PRO 6.0\nДоступ владельца подтверждён.\nСигналы, новости и импульсы отправляются отдельными сообщениями.\nВыбери действие:',reply_markup=keyboard())
async def reply_analysis(update,context,kind):
    if not await owner_only(update,context):return
    msg=await update.effective_message.reply_text('⏳ Анализирую рынок...')
    try:
        if kind=='signal':
            x=await asyncio.to_thread(analyze_market); answer=format_signal(x)
            if x['side'] in ('BUY','SELL'):
                answer += '\n\n'+('✅ Добавлено в виртуальное сопровождение.' if create_trade(x) else '⚠️ Уже есть активная виртуальная сделка.')
        elif kind=='analysis': x=await asyncio.to_thread(analyze_market); answer=analysis_text(x)
        elif kind=='news': answer=await asyncio.to_thread(news_text)
        elif kind=='impulse': answer=impulse_text(await asyncio.to_thread(detect_impulse))
        elif kind=='levels': answer=levels_text(await asyncio.to_thread(detect_levels))
        elif kind=='risk':
            setup=await asyncio.to_thread(analyze_market); answer=risk_text(setup=setup)
            if setup['side']=='WAIT': answer += '\n\nСейчас нет подтверждённого направления; лот для входа не рассчитывается.'
        await msg.edit_text(answer)
    except Exception as e:
        log.exception('Ошибка команды %s',kind); await msg.edit_text(f'⚠️ Не удалось получить данные. Попробуй позже.\n{str(e)[:250]}')
async def cmd_signal(u,c): await reply_analysis(u,c,'signal')
async def cmd_analysis(u,c): await reply_analysis(u,c,'analysis')
async def cmd_news(u,c): await reply_analysis(u,c,'news')
async def cmd_impulse(u,c): await reply_analysis(u,c,'impulse')
async def cmd_levels(u,c): await reply_analysis(u,c,'levels')
async def cmd_risk(u,c): await reply_analysis(u,c,'risk')
async def cmd_trade(u,c):
    if await owner_only(u,c): await u.effective_message.reply_text(trade_text())
async def cmd_stats(u,c):
    if await owner_only(u,c): await u.effective_message.reply_text(stats_text())
async def cmd_history(u,c):
    if await owner_only(u,c): await u.effective_message.reply_text(history_text())
async def cmd_status(u,c):
    if await owner_only(u,c): await u.effective_message.reply_text(f"🥇 GOLD AI PRO 6.0\nСистема работает\nИнструмент: {SYMBOL}\nТФ: M5/M15/H1/H4\nEMA/RSI/MACD/ATR\nАвто: {'ВКЛ' if AUTO_ENABLED else 'ВЫКЛ'}\nАктивная виртуальная сделка: {'ДА' if ACTIVE_TRADE else 'НЕТ'}\nЗакрытых сделок: {len(CLOSED_TRADES)}\nID владельца: {OWNER_TELEGRAM_ID}")
async def cmd_auto_on(u,c):
    global AUTO_ENABLED
    if await owner_only(u,c): AUTO_ENABLED=True; save_state(); await u.effective_message.reply_text('🟢 Автоматические сигналы включены.')
async def cmd_auto_off(u,c):
    global AUTO_ENABLED
    if await owner_only(u,c): AUTO_ENABLED=False; save_state(); await u.effective_message.reply_text('🔕 Автоматические сигналы, новости и импульсы выключены. Сопровождение открытой виртуальной сделки продолжится.')
async def cmd_help(u,c):
    if await owner_only(u,c): await u.effective_message.reply_text('/start — меню\n/signal — сигнал\n/analysis — анализ M5/M15/H1/H4\n/news — новости USD\n/impulse — большой импульс\n/levels — поддержка/сопротивление и ложный пробой\n/risk — расчёт риска\n/trade — виртуальная сделка\n/stats — статистика\n/history — история\n/status — статус\n/auto_on /auto_off — автоматика\n/id — Telegram ID\n\nБот не открывает реальные сделки.')

async def menu_router(update,context):
    if not await owner_only(update,context):return
    routes={'📡 СИГНАЛ':cmd_signal,'📊 АНАЛИЗ':cmd_analysis,'🎯 МОЯ СДЕЛКА':cmd_trade,'💰 СТАТИСТИКА':cmd_stats,
            '📰 НОВОСТИ':cmd_news,'⚡ ИМПУЛЬС':cmd_impulse,'🧲 УРОВНИ / ЛОЖНЫЙ ПРОБОЙ':cmd_levels,'🛡 РИСК':cmd_risk,
            '🟢 АВТО ВКЛ':cmd_auto_on,'🔕 АВТО ВЫКЛ':cmd_auto_off,'ℹ️ СТАТУС':cmd_status,'📜 ИСТОРИЯ':cmd_history,'❓ ПОМОЩЬ':cmd_help}
    fn=routes.get((update.effective_message.text or '').strip())
    if fn: await fn(update,context)

# --------------------- AUTOMATION: EACH MESSAGE SEPARATELY ---------------------
async def auto_signal_job(context):
    global LAST_AUTO_KEY
    if not AUTO_ENABLED or ACTIVE_TRADE:return
    try:
        x=await asyncio.to_thread(analyze_market)
        if x['key']==LAST_AUTO_KEY:return
        LAST_AUTO_KEY=x['key']; save_state()
        if x['side'] in ('BUY','SELL'):
            created=create_trade(x)
            await send_owner(context,format_signal(x)+('\n\n✅ Виртуальное сопровождение включено.' if created else '\n\n⚠️ Есть активная виртуальная сделка.'))
        # WAIT не спамим автоматически; пользователь может запросить /signal.
    except Exception: log.exception('Автосигнал: ошибка')

async def news_impulse_job(context):
    global LAST_IMPULSE_KEY
    if not AUTO_ENABLED:return
    try:
        for n in await asyncio.to_thread(get_news):
            mins=(n['time']-datetime.now(timezone.utc)).total_seconds()/60
            if not -5<=mins<=30:continue
            key=n['title']+'|'+n['time'].isoformat()
            if key in LAST_NEWS_ALERTS:continue
            LAST_NEWS_ALERTS.add(key); save_state()
            await send_owner(context,'📰 GOLD AI PRO — НОВОСТЬ\n━━━━━━━━━━━━━━━━━━\n'+f"🇺🇸 {n['title']}\n⏰ {n['time'].strftime('%d.%m.%Y %H:%M UTC')}\nПрогноз: {n['forecast']}\nПредыдущее: {n['previous']}\n\n⚠️ Возможна волатильность. Направление реакции заранее неизвестно.")
    except Exception: log.exception('Автоматические новости недоступны')
    try:
        x=await asyncio.to_thread(detect_impulse)
        if x and x['key']!=LAST_IMPULSE_KEY:
            LAST_IMPULSE_KEY=x['key']; save_state(); await send_owner(context,impulse_text(x))
    except Exception: log.exception('Автоматический импульс недоступен')

async def post_init(app):
    if app.job_queue is None: raise RuntimeError('JobQueue не установлен. Добавь python-telegram-bot[job-queue] в requirements.txt')
    app.job_queue.run_repeating(auto_signal_job,interval=AUTO_SECONDS,first=45,name='auto_signal')
    app.job_queue.run_repeating(news_impulse_job,interval=300,first=90,name='news_impulse')
    app.job_queue.run_repeating(trade_tracker,interval=TRACK_SECONDS,first=120,name='trade_tracker')
    log.info('GOLD AI PRO 6.0 запущен; owner=%s; symbol=%s',OWNER_TELEGRAM_ID,SYMBOL)

def main():
    if not BOT_TOKEN: raise RuntimeError('BOT_TOKEN отсутствует в Render Environment')
    load_state()
    app=Application.builder().token(BOT_TOKEN).post_init(post_init).build()
    handlers={'id':cmd_id,'start':cmd_start,'signal':cmd_signal,'analysis':cmd_analysis,'news':cmd_news,'impulse':cmd_impulse,
              'levels':cmd_levels,'risk':cmd_risk,'trade':cmd_trade,'stats':cmd_stats,'history':cmd_history,'status':cmd_status,
              'auto_on':cmd_auto_on,'auto_off':cmd_auto_off,'help':cmd_help}
    for name,fn in handlers.items(): app.add_handler(CommandHandler(name,fn))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND,menu_router))
    app.run_polling(drop_pending_updates=True,allowed_updates=Update.ALL_TYPES)

if __name__=='__main__': main()
