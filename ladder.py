"""
Модули с докупками (DRY-пакет 3.11, одобрен владельцем) — чистые правила без I/O, один в один с исследованиями.
Шаг — закрытый часовой бар; время — начало бара (мс UTC).

DCA — бот усреднения N40bull (раунд 32, scripts/trend_grid_study.py: Cycle, step, decide, simulate):
  база 1 часть по open часа (тейкер 0.10% + слип 0.05%); 6 страховочных лимиток на −0.80 / −2.14 / −4.37 / −8.09 /
  −14.32 / −24.71% от первой покупки, объёмы 1, 2, 4, 8, 16, 32 (всего 64 части = доля баланса модуля на момент решения),
  мейкер 0.036%; стоп: low или open ≤ −40% от первой покупки → всё по рынку (тейкер + слип), монета больше не торгуется;
  тейк: +2% от средней всего набранного (не в час последней докупки), мейкер; фандинг — фактический, за часы удержания;
  слоты: до 3 ботов; после тейка или стопа слот разыгрывается заново — монета топ-100 по капитализации с наибольшим
  ростом за 480 часовых баров; новые боты только при BTC D1 BULL накануне (EMA50 > EMA200 и close > EMA50).
GRID — сетка A7 при глубоком (GRID_DEEP) или мелком (GRID_SHALLOW, 60e) откате BTC (раунд 36, scripts/grid_regime.py:
  simulate, RANGE7; разбор 3.11; состояние BTC — LadderConfig.btc_state):
  сигнал на закрытии дня: ATR14 (простое среднее TR) ≥ 10.3% цены и close ниже EMA20 на ≥ 0.58 ATR; монета топ-100 с
  оборотом ≥ $1 млн; BTC в тот же день — в состоянии модуля (глубокий: EMA50 > EMA200, close ≤ EMA50 и < EMA200;
  мелкий: то же, но close ≥ EMA200);
  сессия с open 00:00 UTC следующего дня, не дольше 168 часовых баров; депозит — доля баланса модуля на старте;
  лонг: шаг 0.5 ATR от первой покупки сделки, 7 страховочных × 1.2, тейк +0.5 ATR от средней (не в час докупки),
  после тейка сразу новая сделка; плечо 2: ликвидация (low ≤ средняя × (1 − 1/2 + 0.5%), если выше нижнего края
  коридора) — минус маржа; коридор ±4 ATR от цены старта: вниз — стоп по рынку, вверх — закрыть и конец сессии.
"""
from __future__ import annotations

import json
import math
from dataclasses import asdict, dataclass, field

from breakout.indicators import Bar

HOUR = 3_600_000
DAY = 86_400_000
TAKER, MAKER, SLIP = 0.001, 0.00036, 0.0005

DCA_STEP0, DCA_STEP_X, DCA_SAFETY = 0.008, 1.67, 6
DCA_LEVELS: tuple[tuple[float, float], ...] = tuple(
    (DCA_STEP0 * sum(DCA_STEP_X ** j for j in range(k)), 2.0 ** (k - 1)) for k in range(1, DCA_SAFETY + 1))
DCA_UNITS = 1 + sum(units for _, units in DCA_LEVELS)          # 64
DCA_TAKE, DCA_STOP, DCA_MOM_BARS = 0.02, 0.40, 20 * 24

GRID_STEP_ATR, GRID_ORDERS, GRID_MULT, GRID_TP_ATR = 0.5, 7, 1.2, 0.5
GRID_LEVERAGE, GRID_CORRIDOR_ATR, GRID_BARS, GRID_MMR = 2.0, 4.0, 7 * 24, 0.005
GRID_UNITS = 1.0 + sum(GRID_MULT ** k for k in range(1, GRID_ORDERS + 1))
GRID_ATR_MIN, GRID_EXT20_MAX = 0.103, -0.58

REASON_RU = {"TAKE": "тейк", "STOP": "стоп", "LIQ": "ликвидация", "UP": "выход вверх", "TIME": "время"}


@dataclass(frozen=True)
class Exit:
    price: float
    fee: float
    reason: str                    # TAKE | STOP


# ───────────────────────── бот усреднения ─────────────────────────

@dataclass
class DcaCycle:
    first: float
    unit_usd: float
    start_ts: int
    qty: float = 0.0
    cost: float = 0.0
    fees: float = 0.0
    funding: float = 0.0
    filled: int = 0
    last_fill_ts: int = -1
    min_low: float = math.inf

    def buy(self, px: float, usd: float, fee: float, ts: int) -> None:
        self.qty += usd / px
        self.cost += usd
        self.fees += usd * fee
        self.last_fill_ts = ts

    def value(self, px: float) -> float:
        """Результат при закрытии по px без комиссии выхода."""
        return self.qty * px - self.cost - self.fees - self.funding

    def close_pnl(self, ex: Exit) -> float:
        return self.value(ex.price) - self.qty * ex.price * ex.fee

    @property
    def avg(self) -> float:
        return self.cost / self.qty


def dca_unit(balance: float, share: float) -> float:
    """Объём одной части: полный объём цикла (64 части) = share баланса."""
    return share * balance / DCA_UNITS


def dca_open(bar_open: float, ts: int, unit_usd: float) -> DcaCycle:
    if bar_open <= 0 or unit_usd <= 0:
        raise ValueError(f"старт бота: цена {bar_open}, часть ${unit_usd}")
    cyc = DcaCycle(bar_open, unit_usd, ts)
    cyc.buy(bar_open, unit_usd, TAKER + SLIP, ts)
    return cyc


def dca_step(cyc: DcaCycle, bar: Bar, marks: dict[int, float]) -> Exit | None:
    """Закрытый час открытого цикла: докупки, стоп, тейк (trend_grid_study.step); без выхода — отметка фандинга."""
    cyc.min_low = min(cyc.min_low, bar.l)
    while cyc.filled < DCA_SAFETY:
        dev, units = DCA_LEVELS[cyc.filled]
        level = cyc.first * (1 - dev)
        if bar.l > level:
            break
        cyc.buy(min(level, bar.o), units * cyc.unit_usd, MAKER, bar.t)
        cyc.filled += 1
    stop_px = cyc.first * (1 - DCA_STOP)
    if bar.o <= stop_px or bar.l <= stop_px:
        return Exit(min(bar.o, stop_px), TAKER + SLIP, "STOP")
    if bar.t > cyc.last_fill_ts:
        take = cyc.avg * (1 + DCA_TAKE)
        if bar.o >= take or bar.h >= take:
            return Exit(max(bar.o, take), MAKER, "TAKE")
    add_mark(marks, bar, cyc.qty)
    return None


def momentum(bars: list[Bar], k: int) -> float | None:
    """Рост за DCA_MOM_BARS баров к бару k (по индексу, как в исследовании)."""
    if k < DCA_MOM_BARS:
        return None
    return bars[k].c / bars[k - DCA_MOM_BARS].c - 1


def rank_by_momentum(candidates: dict[str, float], free: int) -> list[str]:
    """Свободные слоты — монетам с наибольшим ростом; равенство — по тикеру."""
    return [s for _, s in sorted((-m, s) for s, m in candidates.items())[:max(0, free)]]


# ───────────────────────── сетка ─────────────────────────

@dataclass
class GridDeal:
    first: float
    qty: float = 0.0
    cost: float = 0.0
    filled: int = 0
    last_fill_ts: int = -1

    def add(self, px: float, usd: float, ts: int) -> None:
        self.qty += usd / px
        self.cost += usd
        self.last_fill_ts = ts

    @property
    def avg(self) -> float:
        return self.cost / self.qty

    def pnl(self, px: float) -> float:
        return self.qty * px - self.cost


@dataclass
class GridSession:
    p0: float
    atr_abs: float
    deposit: float
    start_ts: int
    pnl: float = 0.0               # до комиссий и фандинга
    fees: float = 0.0
    funding: float = 0.0
    deals: int = 0
    bars: int = 0
    deal: GridDeal | None = None
    corridor_atr: float = GRID_CORRIDOR_ATR   # 149 (C): 3 ATR; прежние сессии без поля — 4 ATR
    max_bars: int = GRID_BARS                 # 149 (C): 336 ч
    regrid_left: int = 0                      # 149 (C): после стопа — ещё одна сессия с цены стопа (тот же ATR%)

    @property
    def base(self) -> float:
        return self.deposit * GRID_LEVERAGE / GRID_UNITS

    @property
    def lo(self) -> float:
        return self.p0 - self.corridor_atr * self.atr_abs

    @property
    def hi(self) -> float:
        return self.p0 + self.corridor_atr * self.atr_abs

    @property
    def net(self) -> float:
        return self.pnl - self.fees - self.funding

    def unrealized(self, px: float) -> float:
        return self.net + (self.deal.pnl(px) if self.deal is not None else 0.0)


def grid_signal(atr_pct: float | None, ext20: float | None) -> bool:
    """RANGE7 раунда 36: ATR14 ≥ 10.3% цены и close ниже EMA20 на ≥ 0.58 ATR."""
    return atr_pct is not None and ext20 is not None and atr_pct >= GRID_ATR_MIN and ext20 <= GRID_EXT20_MAX


def grid_open(p0: float, atr_pct: float, deposit: float, ts: int, corridor_atr: float = GRID_CORRIDOR_ATR,
              max_bars: int = GRID_BARS, regrid: int = 0) -> GridSession:
    if p0 <= 0 or atr_pct <= 0 or deposit <= 0:
        raise ValueError(f"старт сетки: цена {p0}, ATR {atr_pct}, депозит ${deposit}")
    if corridor_atr <= GRID_STEP_ATR or max_bars < 1 or regrid < 0:
        raise ValueError(f"сетка: коридор {corridor_atr} ATR, срок {max_bars} ч, повторов {regrid}")
    return GridSession(p0, atr_pct * p0, deposit, ts, corridor_atr=corridor_atr, max_bars=max_bars, regrid_left=regrid)


def _grid_close(s: GridSession, px: float) -> None:
    s.pnl += s.deal.pnl(px)
    s.fees += s.deal.qty * px * (TAKER + SLIP)
    s.deal = None


def grid_step(s: GridSession, bar: Bar, marks: dict[int, float]) -> str | None:
    """Закрытый час сессии (grid_regime.simulate) → исход, если сессия окончена: LIQ | STOP | UP | TIME.
    Сделка открыта на конец часа — отметка фандинга (и в последний час сессии, до закрытия по времени)."""
    s.bars += 1
    if s.deal is None:
        s.deal = GridDeal(bar.o)
        s.deal.add(bar.o, s.base, bar.t)
        s.fees += s.base * (TAKER + SLIP)
    deal = s.deal
    step = GRID_STEP_ATR * s.atr_abs
    while deal.filled < GRID_ORDERS:
        level = deal.first - step * (deal.filled + 1)
        if bar.l > level:
            break
        usd = s.base * GRID_MULT ** (deal.filled + 1)
        deal.add(min(level, bar.o), usd, bar.t)
        s.fees += usd * MAKER
        deal.filled += 1
    liq = deal.avg * (1 - 1 / GRID_LEVERAGE + GRID_MMR)
    if bar.l <= liq and liq >= s.lo:
        s.pnl -= deal.cost / GRID_LEVERAGE
        s.deal = None
        return "LIQ"
    if bar.l <= s.lo:
        _grid_close(s, min(s.lo, bar.o))
        return "STOP"
    take = deal.avg + GRID_TP_ATR * s.atr_abs
    if bar.t > deal.last_fill_ts and bar.h >= take:
        px = max(take, bar.o)
        s.pnl += deal.pnl(px)
        s.fees += deal.qty * px * MAKER
        s.deals += 1
        s.deal = None
    if bar.h >= s.hi:
        if s.deal is not None:
            _grid_close(s, max(s.hi, bar.o))
        return "UP"
    if s.deal is not None:
        add_mark(marks, bar, s.deal.qty)
    if s.bars >= s.max_bars:
        if s.deal is not None:
            _grid_close(s, bar.c)
        return "TIME"
    return None


# ───────────────────────── фандинг по часам удержания ─────────────────────────

def add_mark(marks: dict[int, float], bar: Bar, qty: float) -> None:
    """Позиция открыта на конец часа: при расчёте фандинга в bar.t + 1 ч платится ставка × qty × close."""
    marks[bar.t + HOUR] = qty * bar.c


def settle_marks(marks: dict[int, float], rates: dict[int, float], expire_before: int) -> float:
    """Фандинг по отметкам с опубликованной ставкой (лонг платит положительную); отметки без расчёта старше
    expire_before — часы без расчёта, удаляются. Возвращает уплаченное (+) / полученное (−)."""
    paid = 0.0
    for ts in sorted(marks):
        if ts in rates:
            paid += rates[ts] * marks.pop(ts)
        elif ts < expire_before:
            marks.pop(ts)
    return paid


# ───────────────────────── строка журнала ─────────────────────────

@dataclass
class LadderRow:
    """Цикл бота или сессия сетки в журнале (таблица ladders)."""
    module: str
    symbol: str
    kind: str                                  # dca | grid
    status: str                                # pending | open | closed
    signal_ts: int                             # час (dca) или день (grid) решения
    deposit: float                             # dca: полный объём цикла; grid: депозит сессии
    id: int | None = None
    start_ts: int | None = None
    last_bar_ts: int | None = None
    end_ts: int | None = None
    state: dict = field(default_factory=dict)  # DcaCycle / GridSession + отметки фандинга
    pnl_usd: float | None = None
    reason: str | None = None
    fills: int | None = None                   # dca: страховочных; grid: тейков
    rank: int | None = None
    btc_state: str | None = None
    note: str | None = None


def dump_state(obj: DcaCycle | GridSession, marks: dict[int, float]) -> dict:
    data = asdict(obj)
    if isinstance(obj, DcaCycle) and math.isinf(obj.min_low):
        data["min_low"] = None
    data["marks"] = {str(k): v for k, v in marks.items()}
    return data


def load_dca(state: dict) -> tuple[DcaCycle, dict[int, float]]:
    data = dict(state)
    marks = {int(k): float(v) for k, v in data.pop("marks", {}).items()}
    if data.get("min_low") is None:
        data["min_low"] = math.inf
    return DcaCycle(**data), marks


def load_grid(state: dict) -> tuple[GridSession, dict[int, float]]:
    data = dict(state)
    marks = {int(k): float(v) for k, v in data.pop("marks", {}).items()}
    deal = data.pop("deal", None)
    return GridSession(**data, deal=GridDeal(**deal) if deal else None), marks


def state_json(row: LadderRow) -> str:
    return json.dumps(row.state, ensure_ascii=False)
