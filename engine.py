"""
Правила входа и сопровождения позиции — чистые функции, без I/O.

Повторяют scripts/trend_study.py (run_trade + channel_signal) один в один:
  сигнал на закрытии бара i → вход по open бара i+1;
  стоп = entry ∓ atr_mult × ATR[i];
  на каждом закрытом баре: гэп через стоп (кроме бара входа) → выход по open;
  касание стопа → выход по стопу; иначе безубыток после +be_at_r R (по экстремуму),
  затем трейлинг стопа к min(low)/max(high) последних exit_n баров (только в сторону сделки).
Покупка провала (strategy="dip", scripts/neutral_reversion_study.py, выход FIX10): сигнал — close ниже минимума
entry_n предыдущих баров и ниже EMA50; стоп atr_mult × ATR; без безубытка и трейлинга; выход по close бара,
которым позиция отработала hold_bars баров (бар входа — первый).
Шорт «слом отскока» (strategy="rebound_short", scripts/bear_short.py setup_b + squeeze_breakout.run_trade, раунд 40 B):
альт с EMA50 ≤ EMA200, бывший в ОТСКОКЕ (close > EMA50) в последние 20 баров, закрылся ниже EMA20 после закрытия выше;
стоп — максимум high 21 бара по сигнальный + 0.5 ATR14 (простое среднее TR, как в исследовании) — уровень фиксируется
при сигнале; без безубытка; трейлинг по максимуму exit_n баров; выход по close через max_hold_bars баров.
Лонг выхода из BEAR (strategy="rebound_long", scripts/alt_pullback_trades.py C41base, раунд 41): альт перешёл из BEAR
(EMA50 ≤ EMA200, close ≤ EMA50) в ОТСКОК (close > EMA50 при EMA50 ≤ EMA200); стоп — минимум low 21 бара − 0.5 ATR14;
остальное как у шорта слома отскока (зеркально).
Входы с фиксированным выходом (FIXED_EXIT_STRATEGIES): стоп atr_mult × ATR14 (простое среднее TR) от цены входа, без
безубытка и трейлинга (trail=False), выход по close бара max_hold_bars (бар входа — первый); фандинг фактический.
  "young_short" (scripts/bear_d1_study.young_trades, раунд 47b Y5): альт перешёл из BEAR в ОТСКОК при BTC BEAR, который
  держится не дольше max_regime_days дней подряд (считая день сигнала). На 4H (scripts/h4_stage.bear_trade, Y-4H-30,
  раунд 56) — те же правила на свечах 4H, режим BTC и его длина — по дню накануне свечи сигнала (regime_day).
  "laggard_long" (scripts/bull_d1_gaps.lag_trades + маска «BTC ОТКАТ глубокий», раунд 48b): первый день сочетания
  «BTC ОТКАТ глубокий × альт в BEAR во вселенной» (накануне сочетания не было).
Лонг-ловушка T* (strategy="ema_trap_long", scripts/trap_109.py, раунды 105–109; DRY-тень по решению владельца 11.11):
  сигнал — второе закрытие подряд выше пучка EMA 9/26/50/100 (за два бара до этого — не выше), а последнее пробитие
  пучка вниз (два закрытия ниже) было 5–10 дней назад; монета топ-100, ≥ 220 баров. Исключено всё, что в разборе 106
  устойчиво хуже: провал от верха пучка до минимума с пробития вниз < 2.44 ATR14, стоп ближе 1.03 ATR14 от входа,
  ATR14 / цена ≥ 6.47%, разброс пучка < 0.44 ATR14 (как T* раунда 109; «пила» не исключается — в 106 у ловушки n < 20).
  Стоп при сигнале — EMA100 − 0.5 ATR14; после закрытия ≥ +1R трейлинг к EMA26 − 0.25 ATR14 (только вверх);
  выход по close бара max_hold_bars (200). Вход — open формирующегося бара (он же проверяется при сигнале).
Шорт пробоя из сжатия у EMA200 (strategy="squeeze_short", scripts/squeeze_short_113.py, раунды 108 / 112 / 113;
  DRY-тень с 12.11): закрытие ниже EMA 9/26/50, пересечение вниз ≤ 5 баров назад; медвежье поглощение телом; разброс
  EMA 9/26/50 < 0.49 ATR14; |EMA50 − EMA50 10 баров назад| < 0.23 ATR14; цена ниже EMA200 не дальше 2.93 ATR14; режим
  BTC не «ОТКАТ глубокий» (через short_regimes). Стоп — максимум двух последних свечей + 0.5 ATR14; после закрытия
  ≥ +1R — трейлинг к EMA26 + 0.25 ATR14 (trail_to_ema26), срок max_hold_bars (200). Вход — open формирующегося бара.
Шорт после листинга (strategy="listing_short", scripts/listings_150e.py, вариант P10 L1 5д; DRY с 17.11): вчерашний
  бар монеты — день её листинга на Binance / OKX / Upbit (ctx.listed_day из breakout/listings.py), у монеты ≥ 15 дневок
  до него; продажа по open следующего бара; стоп = вход × (1 + stop_pct); без трейлинга; выход по close бара
  max_hold_bars (бар входа — первый).
Шорт перед разлоком (strategy="unlock_short", scripts/unlocks_151d.py, U−7 → U+1, стоп +10%; DRY с 24.11): через 8 дней
  после дня сигнального бара — разлок ≥ 3% предложения (ctx.unlock_day из breakout/unlocks.py), у монеты ≥ 40 дневок;
  продажа по open следующего бара (день U−7); стоп = вход × (1 + stop_pct); без трейлинга; выход по close бара
  max_hold_bars = 9 (бар входа — первый, последний — день U+1).
Шорт после креста EMA9 / EMA26 вниз с подтверждением (strategy="cross_short", scripts/r335c.py S-E2-X1; DRY с 16.12): крест
  EMA9 под EMA26 на дне k (k ≥ 60); первый день i ∈ (k; k + 10], когда (EMA26 − EMA9) / ATR14 (простое среднее TR) ≥ 0.5 и
  close ниже минимума low 20 дней до креста (EMA9 всё время ниже EMA26); шорт по open следующего дня; стоп — максимум high
  10 дней по день сигнала (≤ 60% от close); выход — EMA9 выше EMA26 на закрытии, стоп или close 180-го дня.
Шорт на ретесте снизу (strategy="retest_short_200" / "retest_short_100", scripts/r338e.py + r338f.py; DRY с 17.12): после
  креста EMA50 под EMA200 / EMA100 — close ниже медленной на ≥ 0.5 ATR, касание снизу (high ≥ медленной − 0.25 ATR), первый
  close ниже медленной в 5 дн. → шорт по open следующего дня; стоп — медленная + 1 ATR (≥ 1 ATR от входа); цель 2R / 3R; 120 дн.
Контекст рынка, которого нет в свечах монеты (режим вчера, длина режима, монета во вселенной накануне), — SignalContext.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

from breakout.config import (
    ATR_LEN, BE_LOCK, BE_LOCK_FROM, EMA_FAST, EMA_SLOW, MAX_NOTIONAL, MOM_BARS, SAME_EXPOSURE, SLIP_PCT, ModuleConfig,
)
from breakout.indicators import (
    STATE_BEAR, STATE_PULLBACK_DEEP, STATE_REBOUND, Bar, atr, atr_sma, ema, state4,
)

FIXED_EXIT_STRATEGIES = ("young_short", "laggard_long")
TRAP_CLUSTER, TRAP_ATR_LEN, TRAP_MIN_BARS = (9, 26, 50, 100), 14, 220
TRAP_DAYS_MIN, TRAP_DAYS_MAX = 5, 10                 # последнее пробитие вниз — 5…10 баров назад
TRAP_STOP_PAD, TRAP_TRAIL_PAD, TRAP_TRAIL_AT_R = 0.5, 0.25, 1.0
TRAP_MIN_DEPTH, TRAP_MIN_ROOM, TRAP_MAX_ATR_PCT, TRAP_MIN_SPREAD = 2.44, 1.03, 0.0647, 0.44
SQZ_FAST, SQZ_FRESH, SQZ_MAX_SPREAD, SQZ_MAX_SLOPE50, SQZ_MAX_BELOW200, SQZ_STOP_PAD = (9, 26, 50), 5, 0.49, 0.23, 2.93, 0.5
TRAIL_EMA26_STRATEGIES = ("ema_trap_long", "squeeze_short")
FIXED_ATR_LEN = 14
BOUNCE_MIN_BARS = 201                                 # 320: сигнал не раньше 202-й дневки (i ≥ 201)
CROSS_FAST, CROSS_SLOW, CROSS_ATR = 9, 26, 14             # 335c: крест EMA9 / EMA26, ATR14 — простое среднее TR
CROSS_MIN_K, CROSS_CONFIRM, CROSS_SUPPORT = 60, 10, 20    # крест не раньше 61-й дневки; подтверждение ≤ 10 дней; поддержка 20
CROSS_GAP_ATR, CROSS_SWING, CROSS_MAX_STOP = 0.5, 10, 0.60  # средние разошлись ≥ 0.5 ATR; стоп — max high 10 дней, ≤ 60%
RSI2_LOW, RSI2_HIGH, RSI2_WINDOW, RSI2_FAR = 5.0, 60.0, 40, 0.95   # 452: RSI за 2 дня — покупка ниже, выход выше; стоп ближе 95% цены
STRONG_RSI, STRONG_EXIT = 95.0, 50.0                               # 453: сильная монета — RSI за 2 дня выше; выход — ниже
RETEST_SLOW = {"retest_short_200": 200, "retest_short_100": 100, "retest_short_50": 50}   # 338f / 338j: медленная модуля
RETEST_TP = {"retest_short_200": 2.0, "retest_short_100": 3.0, "retest_short_50": 3.0, "cross_4h": 3.0}   # цель — N × риск от входа
RETEST_FAST_N = {"retest_short_50": 26}   # 338j: быстрая EMA26 (у остальных — EMA50)
RETEST_MAX_DAYS = {"retest_short_200": 45, "retest_short_100": 90}   # 338h / 338i: день входа − день креста
RETEST_MIN_AGE = {"retest_short_200": 365, "retest_short_100": 180}  # 338h / 338i: возраст монеты от первой дневки
RETEST_LONG = {"retest_long_200": (50, 200, 30, 5.0)}  # 338n: быстрая, медленная, дней от креста ≤, цель R (лонг акций)
RETEST_FAST, RETEST_ATR, RETEST_AFTER, RETEST_CONFIRM = 50, 14, 180, 5  # EMA50; ATR14; окно 180 дн.; 5 дн. после касания
RETEST_BELOW, RETEST_TOUCH, RETEST_STOP, RETEST_HORIZON = 0.5, 0.25, 1.0, 120  # в ATR; срок сделки в исследовании
LISTING_MIN_BARS = 15                                 # 150e: k ≥ 15 дневок до дня листинга
UNLOCK_MIN_BARS, UNLOCK_LEAD_DAYS = 40, 8             # 151b: ≥ 40 дневок истории; разлок U = день сигнала + 8
EVENT_SHORTS = ("listing_short", "unlock_short")      # шорты по событию: стоп stop_pct, ATR14 как у фиксированных
SPLIT_FACTORS, SPLIT_TOL = (2, 3, 4, 5, 8, 10, 15, 20, 25, 30, 40, 50), 0.04   # сплиты / консолидации акций (BITO 1:2)


@dataclass
class SymbolView:
    """Закрытые бары инструмента + индикаторы; forming — текущий незакрытый бар."""
    symbol: str
    bars: list[Bar]
    ema50: list[float | None]
    atr: list[float | None]
    forming: Bar | None
    ema200: list[float | None] = field(default_factory=list)
    turnover: list[float] = field(default_factory=list)    # оборот по барам (вселенная cap100), иначе пусто

    @classmethod
    def build(cls, symbol: str, bars: list[Bar], forming: Bar | None,
              turnover: list[float] | None = None) -> "SymbolView":
        closes = [b.c for b in bars]
        return cls(symbol, bars, ema(closes, EMA_FAST), atr(bars, ATR_LEN), forming, ema(closes, EMA_SLOW),
                   list(turnover or []))

    def index_of(self, t: int) -> int | None:
        for k in range(len(self.bars) - 1, -1, -1):
            if self.bars[k].t == t:
                return k
            if self.bars[k].t < t:
                return None
        return None


@dataclass
class Position:
    module: str
    symbol: str
    direction: str
    status: str                      # pending | open | closed
    signal_ts: int
    atr_signal: float
    mom: float
    id: int | None = None
    entry_ts: int | None = None
    entry: float | None = None
    stop_init: float | None = None
    stop: float | None = None
    risk: float | None = None
    qty: float | None = None
    risk_cash: float | None = None
    be_done: bool = False
    last_bar_ts: int | None = None
    exit_ts: int | None = None
    exit_price: float | None = None
    exit_reason: str | None = None
    pnl_usd: float | None = None
    r_net: float | None = None
    ext_price_signal: float | None = None   # цена биржи в момент сигнала (телеметрия)
    funding_usd: float | None = None        # фандинг за удержание (+ заплачено), учтён в pnl_usd
    # REAL-нога сделки (breakout/real.py): None — сделка только в модели
    real_status: str | None = None          # opening | open | closing | closed | skipped | error
    real_qty: float | None = None
    real_entry: float | None = None
    real_entry_ts: int | None = None
    real_stop: float | None = None          # стоп, подтверждённый биржей
    real_exit_price: float | None = None
    real_exit_ts: int | None = None
    real_pnl: float | None = None           # closedPnl биржи (комиссии учтены, фандинг — нет)
    real_note: str | None = None
    real_venue: str | None = None           # spot — нога на споте (S2), иначе перп
    real_fee: float | None = None           # спот: комиссия покупки, $ (биржа взяла её монетой; 459)
    real_stop_id: str | None = None         # спот: id условного ордера стопа
    # Стакан Bybit в момент входа/выхода модели (телеметрия: спред, премия к индексу, фандинг; на модель не влияет)
    q_entry_ts: int | None = None
    q_entry_bid: float | None = None
    q_entry_ask: float | None = None
    q_entry_index: float | None = None
    q_entry_funding: float | None = None
    q_exit_ts: int | None = None
    q_exit_bid: float | None = None
    q_exit_ask: float | None = None
    q_exit_index: float | None = None
    # Сигнал с уровнем стопа, зафиксированным при сигнале (шорт слома отскока): риск = расстояние от входа до уровня
    stop_signal: float | None = None
    # Метки DRY-пакета 3.11 (телеметрия, на модель не влияют): место по капитализации, состояние монеты накануне входа
    # (BULL / ОТКАТ / ОТСКОК / BEAR), сжатие в 10 дней до входа (1/0), состояние BTC накануне (ОТКАТ мелкий / глубокий)
    # и отход BTC от максимума закрытий 30 дней в «обычных» ATR (≤ −2 — «настоящий» откат)
    rank: int | None = None
    rise90: float | None = None             # рост от минимума low 90 дней на день сигнала (раунд 41 D2: ≤ 0.2808 — C41r)
    coin_state: str | None = None
    squeeze10: int | None = None
    btc_state: str | None = None
    btc_drop30: float | None = None
    btc_from_max365: float | None = None    # BTC от максимума закрытий 365 дней накануне входа (P48: ≥ −0.261)
    btc_e200_atr: float | None = None       # 343: close BTC накануне входа от EMA200, в ATR14 (REAL-шорт 4H: ≥ −8)
    btc_bull_days: int | None = None        # 411: дней после последнего дня BULL у BTC накануне входа (REAL YOUNG_SHORT_4H: > 60)
    mkt_e200: float | None = None           # 318c (15.12, метка): индекс рынка модуля акций (QQQ) от EMA200 в день сигнала
    # Метки 115 (телеметрия, на модель не влияют; только дневные модули крипты): оборот 7 / 30 дней накануне входа и доля
    # альтов вселенной выше EMA50 (%) — проверка фильтров F4 (< 0.75) и F1 (< 9.09%) на живых сделках
    turn7_30: float | None = None
    alt_breadth50: float | None = None
    # Метка 117 (телеметрия): сколько сигналов дал модуль на этом баре, включая этот (≥ 10 — у трендовых лонгов лучше)
    crowd: int | None = None
    # Метки 121 (телеметрия): доля счетов в лонге на Bybit и премия перпа к индексу (%) на день перед входом
    long_share: float | None = None
    perp_premium: float | None = None
    # Метки 150g (телеметрия listing_short): биржа листинга и рост дня листинга (close L / close L−1 − 1)
    listing_ex: str | None = None
    pump_l: float | None = None
    # Метка 151d (телеметрия unlock_short): доля предложения в разлоке
    unlock_share: float | None = None
    # Минутная проверка стопа DRY (10.12; IOTX 09.12 — стоп пробит днём, выход узнали в 00:06 следующего дня): последняя
    # проверенная минута; минута пробоя, цена «по минутам» (open минуты, открывшейся за стопом, иначе стоп) и R по ней.
    # Модель закрывается как бэктест (цена стопа, бар выхода), это — телеметрия исполнения
    watch_ts: int | None = None
    stop_min_ts: int | None = None
    stop_min_price: float | None = None
    r_min: float | None = None

    @property
    def sign(self) -> int:
        return 1 if self.direction == "LONG" else -1

    def unrealized_r(self, price: float) -> float:
        if self.entry is None or not self.risk:
            return 0.0
        return self.sign * (price - self.entry) / self.risk


@dataclass(frozen=True)
class SignalContext:
    """Рынок на день сигнала: режим сегодня и накануне, сколько календарных дней подряд держится сегодняшний режим
    (крипта, считая сегодня), была ли монета во вселенной модуля накануне."""
    today: str | None
    yesterday: str | None = None
    run_days: int = 0
    eligible_yesterday: bool = True
    listed_day: str | None = None    # listing_short: день листинга монеты на крупной бирже
    unlock_day: str | None = None    # unlock_short: день разлока монеты


def split_factor(old_price: float, new_price: float) -> float | None:
    """Цена до / после пересчёта истории ≈ k или 1 / k (k из SPLIT_FACTORS, допуск SPLIT_TOL) → это отношение, иначе
    None. Сплит 2:1 → 2 (цены в истории стали вдвое ниже), консолидация 1:2 → 0.5."""
    if old_price <= 0 or new_price <= 0:
        return None
    ratio = old_price / new_price
    return next((f for k in SPLIT_FACTORS for f in (k, 1 / k) if abs(ratio / f - 1) <= SPLIT_TOL), None)


def apply_split(pos: "Position", f: float) -> None:
    """Позиция в цены после сплита: цены и риск / f, объём × f (деньги позиции те же)."""
    for name in ("entry", "stop_init", "stop", "risk", "stop_signal", "atr_signal"):
        value = getattr(pos, name)
        if value is not None:
            setattr(pos, name, value / f)
    if pos.qty is not None:
        pos.qty *= f


def regime_run_days(days: dict[str, str], day: str) -> int:
    """Сколько календарных дней подряд по day включительно режим равен режиму дня day (0 — режима нет)."""
    state = days.get(day)
    if state is None:
        return 0
    n, d = 0, date.fromisoformat(day)
    while days.get(d.isoformat()) == state:
        n += 1
        d -= timedelta(days=1)
    return n


def signal_context(days: dict[str, str], day: str, eligible_yesterday: bool = True) -> SignalContext:
    prev = (date.fromisoformat(day) - timedelta(days=1)).isoformat()
    return SignalContext(days.get(day), days.get(prev), regime_run_days(days, day), eligible_yesterday)


def regime_day(bar: Bar, interval: str) -> str:
    """D1 — режим того же дня (по закрытию); 4H — режим предыдущего закрытого дня."""
    if interval == "D":
        return bar.day
    return (datetime.fromisoformat(bar.day) - timedelta(days=1)).date().isoformat()


def allowed_direction(cfg: ModuleConfig, regime: str | None) -> str | None:
    if not cfg.market_filter:
        return "LONG" if "LONG" in cfg.directions else ("SHORT" if "SHORT" in cfg.directions else None)
    if regime in cfg.long_regimes and "LONG" in cfg.directions:
        return "LONG"
    if regime in cfg.short_regimes and "SHORT" in cfg.directions:
        return "SHORT"
    return None


def own_trend_ok(view: SymbolView, i: int, own: str | None) -> bool:
    """Собственный режим инструмента по тем же правилам, что режим рынка."""
    if own is None:
        return True
    e50 = view.ema50[i]
    e200 = view.ema200[i] if i < len(view.ema200) else None
    if e50 is None or e200 is None:
        return False
    if own == "BULL":
        return e50 > e200 and view.bars[i].c > e50
    return e50 < e200


def detect_signal(view: SymbolView, i: int, cfg: ModuleConfig, direction: str,
                  ctx: SignalContext | None = None) -> bool:
    """Сигнал модуля по закрытию бара i в сторону direction (ctx — нужен входам с фиксированным выходом)."""
    if cfg.strategy == "dip":
        return direction == "LONG" and detect_dip(view, i, cfg)
    if cfg.strategy in ("rebound_short", "rebound_long"):
        return direction == ("SHORT" if cfg.strategy == "rebound_short" else "LONG") and signal_stop(view, i, cfg) is not None
    if cfg.strategy == "young_short":
        return direction == "SHORT" and ctx is not None and young_bear_short(view, i, ctx, cfg.max_regime_days)
    if cfg.strategy == "laggard_long":
        return direction == "LONG" and ctx is not None and laggard_long(view, i, ctx)
    if cfg.strategy == "ema_trap_long":
        return direction == "LONG" and signal_stop(view, i, cfg) is not None
    if cfg.strategy == "squeeze_short":
        return direction == "SHORT" and signal_stop(view, i, cfg) is not None
    if cfg.strategy == "deep_short":
        return direction == "SHORT" and deep_short(view, i, cfg)
    if cfg.strategy == "listing_short":
        return direction == "SHORT" and ctx is not None and listing_short(view, i, ctx)
    if cfg.strategy == "unlock_short":
        return direction == "SHORT" and ctx is not None and unlock_short(view, i, ctx)
    if cfg.strategy == "bounce_short":
        return direction == "SHORT" and ctx is not None and bounce_short(view, i, ctx)
    if cfg.strategy in ("cross_short", "cross_ema9", "cross_4h"):
        return direction == "SHORT" and signal_stop(view, i, cfg) is not None
    if cfg.strategy == "gold_btc":
        return direction == "LONG" and signal_stop(view, i, cfg) is not None
    if cfg.strategy == "rsi2":
        return direction == "LONG" and oversold(view, i, cfg)
    if cfg.strategy == "strong":
        return direction == "LONG" and strong_low(view, i, cfg)
    if cfg.strategy in RETEST_SLOW:
        return direction == "SHORT" and signal_stop(view, i, cfg) is not None
    if cfg.strategy in RETEST_LONG:
        return direction == "LONG" and signal_stop(view, i, cfg) is not None
    return detect_breakout(view, i, cfg, direction)


def listing_short(view: SymbolView, i: int, ctx: SignalContext) -> bool:
    """150e: бар i — день листинга монеты (ctx.listed_day), до него ≥ LISTING_MIN_BARS дневок Bybit."""
    return ctx.listed_day is not None and i >= LISTING_MIN_BARS and view.bars[i].day == ctx.listed_day


def unlock_short(view: SymbolView, i: int, ctx: SignalContext) -> bool:
    """151d: разлок монеты (ctx.unlock_day) через UNLOCK_LEAD_DAYS дней после бара i, истории ≥ UNLOCK_MIN_BARS дневок."""
    if ctx.unlock_day is None or i < UNLOCK_MIN_BARS:
        return False
    lead = date.fromisoformat(ctx.unlock_day) - date.fromisoformat(view.bars[i].day)
    return lead.days == UNLOCK_LEAD_DAYS


def coin_state(view: SymbolView, i: int) -> str | None:
    e200 = view.ema200[i] if i < len(view.ema200) else None
    return state4(view.bars[i].c, view.ema50[i], e200)


def fixed_atr(view: SymbolView, i: int) -> float | None:
    """ATR14 (простое среднее TR) на баре i — стоп входов с фиксированным выходом (sb.STOP_ATR × cn.atr[k])."""
    return atr_sma(view.bars[:i + 1], FIXED_ATR_LEN)[i]


def young_bear_short(view: SymbolView, i: int, ctx: SignalContext, max_days: int | None) -> bool:
    """Y5 (bear_short.setup_a + молодой BEAR): BTC BEAR ≤ max_days дней подряд; альт вчера BEAR, сегодня ОТСКОК."""
    if max_days is None:
        raise ValueError("young_short: нужен max_regime_days")
    if i < REBOUND_LOOK or ctx.today != STATE_BEAR or ctx.run_days > max_days:
        return False
    a = fixed_atr(view, i)
    if a is None or a <= 0:
        return False
    return coin_state(view, i) == STATE_REBOUND and coin_state(view, i - 1) == STATE_BEAR


def laggard_long(view: SymbolView, i: int, ctx: SignalContext) -> bool:
    """48b (bull_d1_gaps.lag_flags): сегодня BTC ОТКАТ глубокий и альт в BEAR, а накануне сочетания не было."""
    if i < REBOUND_LOOK or ctx.today != STATE_PULLBACK_DEEP or coin_state(view, i) != STATE_BEAR:
        return False
    a = fixed_atr(view, i)
    if a is None or a <= 0:
        return False
    was = ctx.yesterday == STATE_PULLBACK_DEEP and ctx.eligible_yesterday and coin_state(view, i - 1) == STATE_BEAR
    return not was


def bounce_level(view: SymbolView, i: int) -> str | None:
    """320: альт в своём нисходящем тренде (EMA50 ≤ EMA200) дотянулся high'ом до EMA200 и закрылся ниже (S200) или
    до EMA50 и закрылся ниже (S50); нужен ATR14. Иначе None."""
    if i < BOUNCE_MIN_BARS or len(view.ema200) <= i:
        return None
    e50, e200, b = view.ema50[i], view.ema200[i], view.bars[i]
    if e50 is None or e200 is None or e50 > e200:
        return None
    a = fixed_atr(view, i)
    if a is None or a <= 0:
        return None
    if b.h >= e200 and b.c < e200:
        return "S200"
    return "S50" if b.h >= e50 and b.c < e50 else None


def bounce_short(view: SymbolView, i: int, ctx: SignalContext) -> bool:
    """320 T: BTC накануне дня сигнала в ОТСКОКЕ (ctx.yesterday) и отбой альта от EMA50 / EMA200 (bounce_level)."""
    return ctx.yesterday == STATE_REBOUND and bounce_level(view, i) is not None


def deep_short(view: SymbolView, i: int, cfg: ModuleConfig) -> bool:
    """423: закрытие ниже минимума entry_n прошлых баров. Рынок («ГЛУБОКО ВНИЗУ») проверяет allowed_direction."""
    return i >= cfg.entry_n and view.bars[i].c < min(b.l for b in view.bars[i - cfg.entry_n:i])


def signal_atr(view: SymbolView, i: int, cfg: ModuleConfig) -> float | None:
    """ATR сигнала для стопа: у входов с фиксированным выходом и шорта отскока (320) — ATR14 исследований, у остальных —
    ATR модуля."""
    if cfg.strategy in FIXED_EXIT_STRATEGIES or cfg.strategy in EVENT_SHORTS or cfg.strategy in ("bounce_short", "deep_short"):
        return fixed_atr(view, i)
    if cfg.strategy in RETEST_LONG:
        return fixed_atr(view, i)                               # 338n: ATR14 исследования (стоп при входе)
    if cfg.strategy == "rsi2":
        return ema_atr(view.bars[:i + 1])
    if cfg.strategy == "strong":
        return fixed_atr(view, i)
    return view.atr[i]


def signal_stop(view: SymbolView, i: int, cfg: ModuleConfig) -> float | None:
    """Уровень стопа, фиксируемый при сигнале (стратегии отскока), иначе None."""
    if cfg.strategy == "rebound_short":
        return rebound_stop(view, i)
    if cfg.strategy == "rebound_long":
        return rebound_long_stop(view, i)
    if cfg.strategy == "ema_trap_long":
        return trap_long_stop(view, i)
    if cfg.strategy == "squeeze_short":
        return squeeze_short_stop(view, i)
    if cfg.strategy == "cross_short":
        return cross_short_stop(view, i)
    if cfg.strategy == "cross_ema9":
        return cross_ema9_stop(view, i)
    if cfg.strategy == "cross_4h":
        return cross_4h_stop(view, i)
    if cfg.strategy == "gold_btc":
        return golden_stop(view, i)
    if cfg.strategy in RETEST_SLOW:
        return retest_short_stop(view, i, RETEST_SLOW[cfg.strategy], RETEST_MAX_DAYS.get(cfg.strategy),
                                 RETEST_MIN_AGE.get(cfg.strategy), RETEST_FAST_N.get(cfg.strategy, RETEST_FAST))
    if cfg.strategy in RETEST_LONG:
        f, s, days, _ = RETEST_LONG[cfg.strategy]
        return retest_long_stop(view, i, f, s, days)
    return None


def below_fast(closes: list[float], lines: dict[int, list[float | None]], k: int) -> bool:
    vals = [lines[n][k] for n in SQZ_FAST]
    return k >= 0 and all(v is not None for v in vals) and closes[k] < min(vals)


def bear_engulf(bars: list[Bar], k: int) -> bool:
    """Тело бара k (медвежье) накрывает тело бара k−1 (как owner_link_112.engulf)."""
    b, p = bars[k], bars[k - 1]
    return b.c < b.o and b.o >= max(p.o, p.c) * 0.999 and b.c <= min(p.o, p.c)


def squeeze_short_stop(view: SymbolView, i: int) -> float | None:
    """Шорт пробоя из сжатия у EMA200 на закрытии бара i при входе по open формирующегося бара → стоп или None."""
    entry_bar = view.forming
    if i < TRAP_MIN_BARS or entry_bar is None or entry_bar.t <= view.bars[i].t or entry_bar.o <= 0:
        return None
    bars = view.bars[:i + 1]
    closes = [b.c for b in bars]
    lines = {n: ema(closes, n) for n in (*SQZ_FAST, 200)}
    a = atr(bars, TRAP_ATR_LEN)[i]
    if a is None or a <= 0 or lines[200][i] is None or lines[50][i - 10] is None or not below_fast(closes, lines, i):
        return None
    fresh = any(below_fast(closes, lines, j) and not below_fast(closes, lines, j - 1) for j in range(i - SQZ_FRESH + 1, i + 1))
    fast = [lines[n][i] for n in SQZ_FAST]
    stop = max(bars[i - 1].h, bars[i].h) + SQZ_STOP_PAD * a
    if (not fresh or not bear_engulf(bars, i) or max(fast) - min(fast) >= SQZ_MAX_SPREAD * a
            or abs(lines[50][i] - lines[50][i - 10]) >= SQZ_MAX_SLOPE50 * a
            or lines[200][i] - closes[i] >= SQZ_MAX_BELOW200 * a or stop <= entry_bar.o):
        return None
    return stop


def cluster_beyond(closes: list[float], lines: dict[int, list[float | None]], k: int, side: int) -> bool:
    """Закрытие бара k за всем пучком TRAP_CLUSTER (side 1 — выше максимума, −1 — ниже минимума)."""
    vals = [lines[n][k] for n in TRAP_CLUSTER]
    if k < 0 or any(v is None for v in vals):
        return False
    return closes[k] > max(vals) if side > 0 else closes[k] < min(vals)


def cluster_signal(closes: list[float], lines: dict[int, list[float | None]], k: int, side: int) -> bool:
    """Второе закрытие подряд за пучком, за два бара до этого — не за ним (owner_ema_104.signals)."""
    return (cluster_beyond(closes, lines, k, side) and cluster_beyond(closes, lines, k - 1, side)
            and not cluster_beyond(closes, lines, k - 2, side))


def trap_long_stop(view: SymbolView, i: int) -> float | None:
    """T*: лонг-ловушка на закрытии бара i при входе по open формирующегося бара → стоп (EMA100 − 0.5 ATR) или None."""
    entry_bar = view.forming
    if i < TRAP_MIN_BARS or entry_bar is None or entry_bar.t <= view.bars[i].t or entry_bar.o <= 0:
        return None
    bars = view.bars[:i + 1]
    closes = [b.c for b in bars]
    lines = {n: ema(closes, n) for n in TRAP_CLUSTER}
    a = atr(bars, TRAP_ATR_LEN)[i]
    if a is None or a <= 0 or not cluster_signal(closes, lines, i, 1):
        return None
    p = next((k for k in range(i - 1, max(TRAP_CLUSTER) - 1, -1) if cluster_signal(closes, lines, k, -1)), None)
    if p is None or not TRAP_DAYS_MIN <= i - p <= TRAP_DAYS_MAX:
        return None
    entry = entry_bar.o
    top = max(lines[n][i] for n in TRAP_CLUSTER)
    spread = top - min(lines[n][i] for n in TRAP_CLUSTER)
    stop = lines[100][i] - TRAP_STOP_PAD * a
    depth = top - min(b.l for b in bars[p:i + 1])
    if (entry - stop < TRAP_MIN_ROOM * a or a / closes[i] >= TRAP_MAX_ATR_PCT or spread < TRAP_MIN_SPREAD * a
            or depth < TRAP_MIN_DEPTH * a):
        return None
    return stop


def rebound_long_stop(view: SymbolView, i: int) -> float | None:
    """Лонг выхода из BEAR на закрытии бара i → уровень стопа (минимум low i−20…i − 0.5 ATR14) или None."""
    if i < REBOUND_LOOK or len(view.ema200) <= i:
        return None
    bars = view.bars[:i + 1]
    a = atr_sma(bars, REBOUND_ATR_LEN)[i]
    if a is None or a <= 0:
        return None
    now = state4(bars[i].c, view.ema50[i], view.ema200[i])
    before = state4(bars[i - 1].c, view.ema50[i - 1], view.ema200[i - 1])
    if now != STATE_REBOUND or before != "BEAR":
        return None
    return min(b.l for b in bars[i - REBOUND_LOOK:i + 1]) - REBOUND_PAD_ATR * a


REBOUND_LOOK, REBOUND_PAD_ATR, REBOUND_ATR_LEN, REBOUND_EMA = 20, 0.5, 14, 20


def rebound_stop(view: SymbolView, i: int) -> float | None:
    """Шорт слома отскока на закрытии бара i → уровень стопа (максимум high i−20…i + 0.5 ATR14) или None."""
    if i < REBOUND_LOOK or len(view.ema200) <= i:
        return None
    bars = view.bars[:i + 1]
    a = atr_sma(bars, REBOUND_ATR_LEN)[i]
    e20 = ema([b.c for b in bars], REBOUND_EMA)
    if a is None or a <= 0 or e20[i] is None or e20[i - 1] is None:
        return None
    if state4(bars[i].c, view.ema50[i], view.ema200[i]) not in (STATE_REBOUND, "BEAR"):
        return None
    if not (bars[i].c < e20[i] and bars[i - 1].c >= e20[i - 1]):
        return None
    if not any(state4(bars[j].c, view.ema50[j], view.ema200[j]) == STATE_REBOUND for j in range(i - REBOUND_LOOK, i)):
        return None
    return max(b.h for b in bars[i - REBOUND_LOOK:i + 1]) + REBOUND_PAD_ATR * a


def cross_lines(bars: list[Bar]) -> tuple[list[float | None], list[float | None], list[float | None]]:
    """EMA9, EMA26 закрытий и ATR14 (простое среднее TR) — как regime_study в раунде 335."""
    closes = [b.c for b in bars]
    return ema(closes, CROSS_FAST), ema(closes, CROSS_SLOW), atr_sma(bars, CROSS_ATR)


def cross_confirmed(bars: list[Bar], e9: list, e26: list, a: list, k: int, m: int) -> bool:
    """День m после креста k: средние разошлись ≥ 0.5 ATR14 и close ниже минимума low 20 дней до креста."""
    lo = min(b.l for b in bars[max(0, k - CROSS_SUPPORT):k])
    return a[m] is not None and a[m] > 0 and (e26[m] - e9[m]) / a[m] >= CROSS_GAP_ATR and bars[m].c < lo


def cross_short_stop(view: SymbolView, i: int) -> float | None:
    """335c S-E2-X1: бар i — первый день подтверждения после креста EMA9 под EMA26 (≤ 10 дней назад) → стоп (max high 10
    дней по i); иначе None."""
    bars = view.bars[:i + 1]
    if i < CROSS_MIN_K + 1:
        return None
    e9, e26, a = cross_lines(bars)
    ok = lambda m: e9[m] is not None and e26[m] is not None    # noqa: E731
    for k in range(i - 1, max(CROSS_MIN_K, i - CROSS_CONFIRM) - 1, -1):
        if not (ok(k) and ok(k - 1)):
            return None
        if e9[k] < e26[k] and e9[k - 1] > e26[k - 1]:
            break
        if e9[k] >= e26[k]:
            return None                                       # после последнего креста вниз EMA9 была выше — нет сетапа
    else:
        return None
    for m in range(k + 1, i + 1):
        if e9[m] >= e26[m]:
            return None                                       # отмена: EMA9 вернулась выше до подтверждения
        if cross_confirmed(bars, e9, e26, a, k, m):
            if m != i:
                return None                                   # подтверждение было раньше — сигнал уже был
            stop = max(b.h for b in bars[i - CROSS_SWING + 1:i + 1])
            return stop if stop / bars[i].c - 1 <= CROSS_MAX_STOP else None
    return None


def cross_ema9_stop(view: SymbolView, i: int, wait: int = 10, pad: float = 0.25, far: float = 2.0) -> float | None:
    """433: бар i — первый после креста EMA9 под EMA26 (≤ wait баров назад), где high дошёл до EMA9, а close ниже обеих средних →
    стоп: старшая из средних + pad ATR14 (EMA по TR); дальше far ATR от close — без сделки."""
    bars = view.bars[:i + 1]
    closes = [b.c for b in bars]
    e9, e26 = ema(closes, CROSS_FAST), ema(closes, CROSS_SLOW)
    k = i
    while k > 0 and e26[k - 1] is not None and e9[k] < e26[k] and i - k <= wait:
        if e9[k - 1] >= e26[k - 1]:
            break
        k -= 1
    else:
        return None
    if k == i or i - k > wait:
        return None
    back = lambda m: bars[m].h >= e9[m] and closes[m] < min(e9[m], e26[m])  # noqa: E731
    if not back(i) or any(back(m) for m in range(k + 1, i)):
        return None
    ranges = [max(b.h, p) - min(b.l, p) for b, p in zip(bars, [bars[0].o, *closes[:-1]])]
    a = ema(ranges, CROSS_ATR)[i]
    stop = max(e9[i], e26[i]) + pad * a
    return stop if 0.002 * closes[i] < stop - closes[i] < far * a else None


def full_days(bars: list[Bar]) -> tuple[list[Bar], list[int]]:
    """Полные сутки из свечей 4 ч: дневные свечи и номер последней свечи каждых суток."""
    days, ends, a = [], [], 0
    for b in range(1, len(bars) + 1):
        if b == len(bars) or bars[b].day != bars[a].day:
            if b - a == 6:
                part = bars[a:b]
                days.append(Bar(part[0].t, part[0].day, part[0].o, max(x.h for x in part), min(x.l for x in part), part[-1].c))
                ends.append(b - 1)
            a = b
    return days, ends


def crossed_down(closes: list[float], wait: int) -> int | None:
    """Номер дня, когда EMA9 закрылась под EMA26, если с тех пор она не вернулась и прошло не больше wait дней."""
    e9, e26 = ema(closes, CROSS_FAST), ema(closes, CROSS_SLOW)
    n = k = len(closes) - 1
    while k > 0 and e26[k - 1] is not None and e9[k] < e26[k] and n - k <= wait:
        if e9[k - 1] >= e26[k - 1]:
            return k
        k -= 1
    return None


def cross_4h_stop(view: SymbolView, i: int, wait: int = 10, pad: float = 0.25, near: float = 0.005, far: float = 0.6) -> float | None:
    """434: до wait дней после дневного креста EMA9 под EMA26 бар i — первая свеча 4 ч, где high дошёл до EMA26, close ниже неё и EMA9
    ниже EMA26 → стоп: старшая из дневных средних + pad ATR14 дня (EMA по TR); ближе near или дальше far от close — без сделки."""
    bars = view.bars[:i + 1]
    days, ends = full_days(bars)
    daily = [d.c for d in days]
    k, n = crossed_down(daily, wait), len(days) - 1
    if k is None or i <= ends[k] or n - k == wait and i > ends[n]:
        return None
    closes = [b.c for b in bars]
    f9, f26 = ema(closes, CROSS_FAST), ema(closes, CROSS_SLOW)
    back = lambda m: bars[m].h >= f26[m] and closes[m] < f26[m] and f9[m] < f26[m]  # noqa: E731
    if not back(i) or any(back(m) for m in range(ends[k] + 1, i)):
        return None
    ranges = [max(d.h, p) - min(d.l, p) for d, p in zip(days, [days[0].o, *daily[:-1]])]
    stop = max(ema(daily, CROSS_FAST)[n], ema(daily, CROSS_SLOW)[n]) + pad * ema(ranges, CROSS_ATR)[n]
    return stop if near * closes[i] < stop - closes[i] < far * closes[i] else None


def cross_4h_exit(pos: Position, view: SymbolView, j: int, cfg: ModuleConfig) -> None:
    """434: бар j закрыл сутки, и дневная EMA9 выше EMA26 → выход по close."""
    days, ends = full_days(view.bars[:j + 1])
    if ends and ends[-1] == j:
        closes = [d.c for d in days]
        fast, slow = ema(closes, CROSS_FAST)[-1], ema(closes, CROSS_SLOW)[-1]
        if slow is not None and fast > slow:
            close_position(pos, view.bars[j], view.bars[j].c, "CROSS_UP", cfg)


def golden_stop(view: SymbolView, i: int, pad: float = 0.25, near: float = 0.005, far: float = 0.6) -> float | None:
    """447: на закрытии дня i EMA9 вышла выше EMA26, накануне была не выше → стоп лонга: младшая из средних − pad ATR14 (EMA по TR);
    ближе near или дальше far от close — без сделки."""
    bars = view.bars[:i + 1]
    closes = [b.c for b in bars]
    fast, slow = ema(closes, CROSS_FAST), ema(closes, CROSS_SLOW)
    if i < 1 or slow[i - 1] is None or fast[i] <= slow[i] or fast[i - 1] > slow[i - 1]:
        return None
    ranges = [max(b.h, p) - min(b.l, p) for b, p in zip(bars, [bars[0].o, *closes[:-1]])]
    stop = min(fast[i], slow[i]) - pad * ema(ranges, CROSS_ATR)[i]
    return stop if near * closes[i] < closes[i] - stop < far * closes[i] else None


def ema_atr(bars: list[Bar]) -> float | None:
    """ATR14 как EMA истинного диапазона — на последнем баре (447, 452)."""
    closes = [b.c for b in bars]
    return ema([max(b.h, p) - min(b.l, p) for b, p in zip(bars, [bars[0].o, *closes[:-1]])], CROSS_ATR)[-1]


def rsi2(view: SymbolView, i: int) -> float | None:
    """452: RSI за 2 дня (Уайлдер) на закрытии бара i; None — цена стоит на месте."""
    closes = [b.c for b in view.bars[max(0, i - RSI2_WINDOW):i + 1]]
    up = down = 0.0
    for was, now in zip(closes, closes[1:]):
        up, down = (up + max(now - was, 0.0)) / 2, (down + max(was - now, 0.0)) / 2
    return 100 * up / (up + down) if up + down > 0 else None


def oversold(view: SymbolView, i: int, cfg: ModuleConfig) -> bool:
    """452: RSI за 2 дня ниже 5. Цена упала ровно во столько раз, как при сплите, или стоп почти у нуля — сделки нет."""
    value, a = rsi2(view, i), ema_atr(view.bars[:i + 1])
    if value is None or a is None or value >= RSI2_LOW or split_factor(view.bars[i - 1].c, view.bars[i].c) is not None:
        return False
    return cfg.atr_mult * a < RSI2_FAR * view.bars[i].c


def strong_low(view: SymbolView, i: int, cfg: ModuleConfig) -> bool:
    """453: RSI за 2 дня выше 95, а закрытие ниже своей EMA200. Рынок («ГЛУБОКО ВНИЗУ») проверяет allowed_direction. Цена скакнула
    больше чем втрое за сутки (пересчёт монеты) или стоп почти у нуля — сделки нет."""
    slow, value, a = view.ema200[i], rsi2(view, i), fixed_atr(view, i)
    if slow is None or value is None or a is None or i < 1:
        return False
    bar, was = view.bars[i], view.bars[i - 1].c
    return value > STRONG_RSI and bar.c < slow and max(bar.c, was) <= 3 * min(bar.c, was) and cfg.atr_mult * a < RSI2_FAR * bar.c


def strong_exit(pos: Position, view: SymbolView, j: int, cfg: ModuleConfig) -> None:
    """453: RSI за 2 дня ниже 50 на закрытии → выход по close."""
    value = rsi2(view, j)
    if value is not None and value < STRONG_EXIT:
        close_position(pos, view.bars[j], view.bars[j].c, "RSI", cfg)


def rsi2_exit(pos: Position, view: SymbolView, j: int, cfg: ModuleConfig) -> None:
    """452: RSI за 2 дня выше 60 на закрытии → выход по close."""
    value = rsi2(view, j)
    if value is not None and value > RSI2_HIGH:
        close_position(pos, view.bars[j], view.bars[j].c, "RSI", cfg)


def golden_gap(view: SymbolView) -> float | None:
    """447, для статуса: на сколько EMA9 дня выше EMA26 на последнем закрытии, доля; None — мало истории."""
    closes = [b.c for b in view.bars]
    fast, slow = ema(closes, CROSS_FAST)[-1], ema(closes, CROSS_SLOW)[-1]
    return None if slow is None else fast / slow - 1


def golden_exit(pos: Position, view: SymbolView, j: int, cfg: ModuleConfig) -> None:
    """447: на закрытии дня j EMA9 не выше EMA26 → выход по close."""
    closes = [b.c for b in view.bars[:j + 1]]
    fast, slow = ema(closes, CROSS_FAST)[-1], ema(closes, CROSS_SLOW)[-1]
    if slow is not None and fast <= slow:
        close_position(pos, view.bars[j], view.bars[j].c, "CROSS_DOWN", cfg)


def cross_exit(pos: Position, view: SymbolView, j: int, cfg: ModuleConfig) -> None:
    """335c X1: EMA9 выше EMA26 на закрытии бара j → выход по close."""
    e9, e26, _ = cross_lines(view.bars[:j + 1])
    if e9[j] is not None and e26[j] is not None and e9[j] > e26[j]:
        close_position(pos, view.bars[j], view.bars[j].c, "CROSS_UP", cfg)


def retest_sm(slow: list, a: list, s: int, entry: float) -> float:
    """338d SM: медленная + 1 ATR, но не ближе 1 ATR от входа."""
    return max(slow[s] + RETEST_STOP * a[s], entry + RETEST_STOP * a[s])


def retest_short_stop(view: SymbolView, i: int, slow_n: int, max_days: int | None = None,
                      min_age: int | None = None, fast_n: int = RETEST_FAST) -> float | None:
    """338e: бар i — сигнал шорта на ретесте медленной снизу после креста EMA50 под неё → стоп SM; иначе None.
    Повторяет автомат исследования от дня креста (касание, сброс, «занято» до стопа прошлой сделки)."""
    bars = view.bars[:i + 1]
    closes = [b.c for b in bars]
    e50, slow, a = ema(closes, fast_n), ema(closes, slow_n), atr_sma(bars, RETEST_ATR)   # e50 — быстрая (EMA26 у _50)
    ok = lambda m: e50[m] is not None and slow[m] is not None and a[m] is not None    # noqa: E731
    if not (ok(i) and e50[i] < slow[i]):
        return None
    k = i
    while k > 0 and ok(k - 1) and e50[k - 1] < slow[k - 1]:
        k -= 1
    if k == 0 or not ok(k - 1) or i - k > RETEST_AFTER:
        return None                                           # нет креста вниз (или окно 180 дн. прошло)
    end = k + RETEST_AFTER
    below, touch, above, busy = False, None, 0, -1
    for r in range(k, i + 1):
        if touch is None:
            below = below or slow[r] - bars[r].c >= RETEST_BELOW * a[r]
            if below and r > busy and bars[r].h >= slow[r] - RETEST_TOUCH * a[r]:
                touch, above = r, 0
            if touch is None:
                continue
        above = above + 1 if bars[r].c > slow[r] else 0
        if above >= 2 or r - touch > RETEST_CONFIRM:
            touch, below = None, False
            continue
        if bars[r].c < slow[r]:
            if r == i:
                if max_days is not None and i + 1 - k > max_days:
                    return None                               # 338h FD: поздний вход после креста
                if min_age is not None and (bars[i].t - bars[0].t) / 86_400_000 < min_age:
                    return None                               # 338h FA: молодая монета
                return retest_sm(slow, a, i, bars[i].c)
            stop = retest_sm(slow, a, r, bars[r + 1].o)
            hit = next((x for x in range(r + 1, min(i, r + RETEST_HORIZON) + 1) if bars[x].h >= stop), None)
            busy = hit if hit is not None else end
            touch, below = None, False
    return None


def retest_long_stop(view: SymbolView, i: int, fast_n: int, slow_n: int, max_days: int) -> float | None:
    """338n (лонг-автомат r338k): бар i — сигнал лонга на ретесте медленной сверху после креста быстрой над ней → стоп
    «медленная − 1 ATR» (не ближе 1 ATR от входа — при входе, fill_entry_at); иначе None. «Занято» — до стопа прошлого сигнала."""
    bars = view.bars[:i + 1]
    closes = [b.c for b in bars]
    fast, slow, a = ema(closes, fast_n), ema(closes, slow_n), atr_sma(bars, RETEST_ATR)
    ok = lambda m: fast[m] is not None and slow[m] is not None and a[m] is not None    # noqa: E731
    if not (ok(i) and fast[i] > slow[i]):
        return None
    k = i
    while k > 0 and ok(k - 1) and fast[k - 1] > slow[k - 1]:
        k -= 1
    if k == 0 or not ok(k - 1) or i - k > RETEST_AFTER:
        return None                                           # нет креста вверх (или окно 180 свечей прошло)
    end = k + RETEST_AFTER
    beyond, touch, back, busy = False, None, 0, -1
    for r in range(k, i + 1):
        if touch is None:
            beyond = beyond or bars[r].c - slow[r] >= RETEST_BELOW * a[r]
            if beyond and r > busy and bars[r].l <= slow[r] + RETEST_TOUCH * a[r]:
                touch, back = r, 0
            if touch is None:
                continue
        back = back + 1 if bars[r].c < slow[r] else 0
        if back >= 2 or r - touch > RETEST_CONFIRM:
            touch, beyond = None, False
            continue
        if bars[r].c > slow[r]:
            if r == i:
                if (bars[i].t - bars[k].t) // 86_400_000 > max_days:
                    return None                               # 338n: от креста до сигнала > 30 дней
                return slow[i] - RETEST_STOP * a[i]
            stop = min(slow[r] - RETEST_STOP * a[r], bars[r + 1].o - RETEST_STOP * a[r])
            hit = next((x for x in range(r + 1, min(i, r + RETEST_HORIZON) + 1) if bars[x].l <= stop), None)
            busy = hit if hit is not None else end
            touch, beyond = None, False
    return None


def retest_long_target(pos: Position, cfg: ModuleConfig) -> float:
    return pos.entry + RETEST_LONG[cfg.strategy][3] * (pos.entry - pos.stop_init)


def retest_target(pos: Position, cfg: ModuleConfig) -> float:
    return pos.entry - RETEST_TP[cfg.strategy] * (pos.stop_init - pos.entry)


def detect_dip(view: SymbolView, i: int, cfg: ModuleConfig) -> bool:
    """Провал: close ниже минимума entry_n предыдущих баров и ниже EMA50 (и выше EMA200, если задан dip_above_ema200)."""
    if i < max(cfg.entry_n, MOM_BARS) or view.ema50[i] is None or view.atr[i] is None:
        return False
    close = view.bars[i].c
    if cfg.dip_above_ema200 and (len(view.ema200) <= i or view.ema200[i] is None or close <= view.ema200[i]):
        return False
    return close < min(b.l for b in view.bars[i - cfg.entry_n:i]) and close < view.ema50[i]


def detect_breakout(view: SymbolView, i: int, cfg: ModuleConfig, direction: str) -> bool:
    """Пробой канала entry_n баров по закрытию бара i в сторону direction."""
    if i < max(cfg.entry_n, MOM_BARS):
        return False
    e50, a = view.ema50[i], view.atr[i]
    if e50 is None or a is None or not own_trend_ok(view, i, cfg.own_trend):
        return False
    window = view.bars[i - cfg.entry_n:i]
    close = view.bars[i].c
    if direction == "LONG":
        return close > max(b.h for b in window) and close > e50
    return close < min(b.l for b in window) and close < e50


def momentum(view: SymbolView, i: int) -> float:
    return view.bars[i].c / view.bars[i - MOM_BARS].c - 1


def exposure_of(symbol: str) -> str:
    """Базовый актив символа: обёртка (ETF с плечом, второй ETF на индекс, ETF на биткоин) → актив, иначе сам символ."""
    return SAME_EXPOSURE.get(symbol, symbol)


def take_slots(ranked: list[Position], slots: int, active: set[str], same_exposure: bool) -> list[Position]:
    """Слоты по очереди сигналов; с same_exposure — не больше одной позиции на базовый актив с учётом открытых."""
    if not same_exposure:
        return ranked[:slots]
    busy = {exposure_of(s) for s in active}
    chosen: list[Position] = []
    for pos in ranked:
        if len(chosen) >= slots:
            break
        if exposure_of(pos.symbol) in busy:
            continue
        busy.add(exposure_of(pos.symbol))
        chosen.append(pos)
    return chosen


def signal_priority(view: SymbolView, i: int, cfg: ModuleConfig) -> float:
    """Порядок занятия слотов: пробой — моментум за 20 баров; провал — глубина (минимум entry_n − close) / ATR."""
    if cfg.strategy == "dip":
        return (min(b.l for b in view.bars[i - cfg.entry_n:i]) - view.bars[i].c) / view.atr[i]
    if cfg.strategy in ("rebound_short", "young_short", "bounce_short"):
        return -momentum(view, i)            # слабейшие раньше; лимит позиций модуля — с запасом на все сигналы
    return momentum(view, i)


def bars_held(pos: Position, view: SymbolView, j: int) -> int:
    """Сколько закрытых баров позиция отработала к бару j включительно (бар входа — первый)."""
    return sum(1 for b in view.bars[:j + 1] if b.t >= pos.entry_ts)


def fill_entry(pos: Position, entry_bar: Bar, balance: float, cfg: ModuleConfig) -> None:
    """Открыть позицию по open бара, следующего за сигнальным."""
    fill_entry_at(pos, entry_bar.o, entry_bar.t, balance, cfg)


def fill_entry_at(pos: Position, price: float, ts: int, balance: float, cfg: ModuleConfig) -> None:
    """Открыть позицию по цене price в момент ts (бары с началом ≥ ts ведут позицию). Стоп, зафиксированный при сигнале,
    оказался за ценой входа (гэп) — сделки нет, как в исследовании: статус cancelled."""
    if price <= 0:
        raise ValueError(f"{pos.symbol}: некорректная цена входа {price}")
    if pos.stop_signal is not None and cfg.strategy in RETEST_LONG and pos.atr_signal > 0:
        pos.stop_signal = min(pos.stop_signal, price - RETEST_STOP * pos.atr_signal)   # 338n: не ближе 1 ATR от входа
    if pos.stop_signal is not None:
        risk = pos.sign * (price - pos.stop_signal)
        if risk <= 0:
            pos.status, pos.exit_reason, pos.entry, pos.entry_ts = "cancelled", "STOP_BEYOND_ENTRY", price, ts
            return
    elif cfg.stop_pct is not None:
        risk = cfg.stop_pct * price
    else:
        risk = cfg.atr_mult * pos.atr_signal
        if risk <= 0:
            raise ValueError(f"{pos.symbol}: нулевой риск при ATR={pos.atr_signal}")
    pos.entry = price
    pos.entry_ts = ts
    pos.risk = risk
    pos.stop_init = pos.stop = pos.entry - pos.sign * risk
    pos.risk_cash = min(balance * cfg.risk_pct, MAX_NOTIONAL * balance * risk / pos.entry)
    pos.qty = pos.risk_cash / risk
    pos.status = "open"


def close_position(pos: Position, bar: Bar, price: float, reason: str, cfg: ModuleConfig) -> None:
    close_at(pos, bar.t, price, reason, cfg)


def close_at(pos: Position, bar_ts: int, price: float, reason: str, cfg: ModuleConfig) -> None:
    """Закрыть позицию по price; bar_ts — начало бара модуля, в котором выход (exit_ts, как у бэктеста)."""
    gross = pos.sign * (price - pos.entry) * pos.qty
    costs = (pos.entry + price) * pos.qty * (cfg.fee_pct + SLIP_PCT)
    pos.exit_price, pos.exit_ts, pos.exit_reason = price, bar_ts, reason
    pos.pnl_usd = gross - costs
    pos.r_net = pos.pnl_usd / pos.risk_cash
    pos.status = "closed"


def settle_funding(pos: Position, rates: list[float]) -> None:
    """Учесть фандинг закрытой позиции: rates — ставки расчётов между входом и выходом."""
    if pos.funding_usd is not None:                         # уже учтён — повтор не удваивает (аудит Qwen 25.11)
        return
    paid = sum(rates) * pos.entry * pos.qty * pos.sign      # лонг платит положительную ставку (номинал по входу — как бэктест)
    pos.funding_usd = paid
    pos.pnl_usd -= paid
    pos.r_net = pos.pnl_usd / pos.risk_cash


def funding_blocks(cfg: ModuleConfig, direction: str, rates8h: list[float]) -> bool:
    """Фильтр лонгов: средний фандинг за 3 дня выше порога — толпа в лонгах, вход пропускается."""
    return (cfg.funding_filter is not None and direction == "LONG" and bool(rates8h)
            and sum(rates8h) / len(rates8h) > cfg.funding_filter)


def _stop_touched(pos: Position, bar: Bar) -> bool:
    return bar.l <= pos.stop if pos.direction == "LONG" else bar.h >= pos.stop


def _gap_through(pos: Position, bar: Bar) -> bool:
    return bar.o < pos.stop if pos.direction == "LONG" else bar.o > pos.stop


@dataclass(frozen=True)
class StopHit:
    """Стоп открытой DRY-позиции, пробитый внутри текущего бара модуля (минутная проверка)."""
    minute_ts: int          # минута пробоя
    bar_ts: int             # начало бара модуля — exit_ts, как у apply_bar
    price: float            # цена модели: стоп, или open бара при гэпе на открытии (как apply_bar)
    reason: str
    fill: float             # «по минутам»: open минуты, открывшейся за стопом, иначе стоп


def minute_stop_hit(pos: Position, minutes: list[Bar], bar_ms: int) -> StopHit | None:
    """Первая минута, где пробит стоп. Модель — как apply_bar на этом баре: гэп за стоп на открытии бара (не бара входа)
    → выход по open, иначе по цене стопа."""
    for m in minutes:
        if not _stop_touched(pos, m):
            continue
        bar_ts = m.t // bar_ms * bar_ms
        gapped = _gap_through(pos, m)
        if gapped and m.t == bar_ts and bar_ts != pos.entry_ts:
            return StopHit(m.t, bar_ts, m.o, "GAP_STOP", m.o)
        return StopHit(m.t, bar_ts, pos.stop, "BE_STOP" if pos.be_done else "STOP", m.o if gapped else pos.stop)
    return None


def r_at_price(pos: Position, price: float, cfg: ModuleConfig) -> float:
    """R закрытой позиции при выходе по price (те же издержки и фандинг, что у модели)."""
    gross = pos.sign * (price - pos.entry) * pos.qty
    costs = (pos.entry + price) * pos.qty * (cfg.fee_pct + SLIP_PCT)
    return (gross - costs - (pos.funding_usd or 0.0)) / pos.risk_cash


def be_level(pos: Position) -> float:
    """Уровень безубытка: вход, а у модулей BE_LOCK (сигналы с BE_LOCK_FROM) — вход плюс издержки круга."""
    lock = BE_LOCK.get(pos.module, 0.0) if pos.signal_ts >= BE_LOCK_FROM else 0.0
    return pos.entry * (1 + pos.sign * lock)


def _be_reached(pos: Position, bar: Bar, be_at_r: float) -> bool:
    level = pos.entry + pos.sign * be_at_r * pos.risk
    return bar.h >= level if pos.direction == "LONG" else bar.l <= level


def trail_to_ema26(pos: Position, view: SymbolView, j: int) -> None:
    """T*: после закрытия ≥ +1R (be_done — флаг трейлинга) стоп тянется к EMA26 − 0.25 ATR14 бара j, только вперёд."""
    bars = view.bars[:j + 1]
    if not pos.be_done and pos.sign * (bars[j].c - pos.entry) >= TRAP_TRAIL_AT_R * pos.risk:
        pos.be_done = True
    if not pos.be_done:
        return
    e26, a = ema([b.c for b in bars], 26)[j], atr(bars, TRAP_ATR_LEN)[j]
    if e26 is None or a is None:
        return
    level = e26 - pos.sign * TRAP_TRAIL_PAD * a
    pos.stop = max(pos.stop, level) if pos.direction == "LONG" else min(pos.stop, level)


def apply_bar(pos: Position, view: SymbolView, j: int, cfg: ModuleConfig) -> bool:
    """Применить закрытый бар j к открытой позиции. True — позиция закрыта."""
    bar = view.bars[j]
    if bar.t != pos.entry_ts and _gap_through(pos, bar):
        close_position(pos, bar, bar.o, "GAP_STOP", cfg)
    elif _stop_touched(pos, bar):
        close_position(pos, bar, pos.stop, "BE_STOP" if pos.be_done else "STOP", cfg)
    elif cfg.strategy == "dip":
        if cfg.hold_bars is None:
            raise ValueError(f"{cfg.name}: для провала нужен hold_bars")
        if bars_held(pos, view, j) >= cfg.hold_bars:
            close_position(pos, bar, bar.c, "TIME", cfg)
    elif cfg.strategy in RETEST_TP and bar.l <= retest_target(pos, cfg):
        close_position(pos, bar, retest_target(pos, cfg), "TARGET", cfg)
    elif cfg.strategy in RETEST_LONG and bar.h >= retest_long_target(pos, cfg):
        close_position(pos, bar, retest_long_target(pos, cfg), "TARGET", cfg)
    elif cfg.max_hold_bars is not None and bars_held(pos, view, j) >= cfg.max_hold_bars:
        close_position(pos, bar, bar.c, "TIME", cfg)
    elif cfg.strategy == "cross_short":
        cross_exit(pos, view, j, cfg)
    elif cfg.strategy == "cross_4h":
        cross_4h_exit(pos, view, j, cfg)
    elif cfg.strategy == "gold_btc":
        golden_exit(pos, view, j, cfg)
    elif cfg.strategy == "rsi2":
        rsi2_exit(pos, view, j, cfg)
    elif cfg.strategy == "strong":
        strong_exit(pos, view, j, cfg)
    elif cfg.strategy == "cross_ema9":
        line = ema([b.c for b in view.bars[:j + 1]], CROSS_SLOW)[j]
        if line is not None and bar.c > line:
            close_position(pos, bar, bar.c, "EMA26", cfg)
    elif cfg.strategy in TRAIL_EMA26_STRATEGIES:
        trail_to_ema26(pos, view, j)
    else:
        if cfg.be_at_r is not None and not pos.be_done and _be_reached(pos, bar, cfg.be_at_r):
            pos.be_done = True
        if pos.be_done:
            pos.stop = max(pos.stop, be_level(pos)) if pos.direction == "LONG" else min(pos.stop, be_level(pos))
        if cfg.trail:
            window = view.bars[max(0, j - cfg.exit_n + 1):j + 1]
            trail = min(b.l for b in window) if pos.direction == "LONG" else max(b.h for b in window)
            pos.stop = max(pos.stop, trail) if pos.direction == "LONG" else min(pos.stop, trail)
    pos.last_bar_ts = bar.t
    return pos.status == "closed"
