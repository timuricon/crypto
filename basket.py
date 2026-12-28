"""
Недельная корзина моментума альтов M28BULL + VT (раунды 147 / 147b–e; DRY по решению владельца 19.11 и 24.11).

Правила (как xsection_147d, вариант VT):
  каждое воскресенье по close (цикл понедельника 00:05 UTC) — только если режим BTC (state4) в воскресенье BULL;
  вселенная — альты топ-100 по капитализации на воскресенье (без BTC), фильтр панели 36 (liquid_enough: ≥ 90 дней
  истории, медиана оборота 30 дней ≥ $1 млн);
  сигнал — рост за 28 дней; по 10% монет с краёв (не меньше 5 в ноге): лонг сильных, шорт слабых, равные веса,
  по 50% капитала корзины на сторону; держим 7 дней (до следующего воскресенья), не BULL — вне рынка;
  VT — объём × min(1.5, max(0.5, медиана прошлых оценок / текущая)); оценка — дневная волатильность новой корзины с её
  весами за прошлые 28 дней; прошлые оценки при первом запуске — по воскресеньям BULL последних SEED_WEEKS недель на
  нынешней вселенной (приближение: выжившие монеты);
  капитал корзины — gross × виртуальный баланс; издержки — оборот весов × cost; фандинг — по факту (лонг платит).
Переоценка — каждый день по закрытиям; отчёт в Telegram — при пересборке (состав, VT, итог недели).
Состояние — JSON-файл на модуль (state_file). DRY-наблюдение, в REAL не идёт.
"""
from __future__ import annotations

import json
import statistics as st
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import numpy as np

from breakout.config import BasketConfig
from breakout.universe import CapUniverse, Klines, liquid_enough

DAY = 86_400_000
SEED_WEEKS = 104
BTC = "BTC"


@dataclass
class Leg:
    sym: str
    notional: float            # $ со знаком (лонг > 0)
    p0: float                  # цена открытия (close воскресенья)
    last: float                # цена последней переоценки


@dataclass
class BasketState:
    cash: float                                    # реализованный результат + старт
    legs: list[Leg] = field(default_factory=list)
    opened_day: str | None = None
    last_day: str | None = None                    # последний переоценённый день
    scale: float = 1.0
    vols: list[float] = field(default_factory=list)
    history: list[list] = field(default_factory=list)   # [день, стоимость]

    @property
    def value(self) -> float:
        return self.cash + sum(x.notional * (x.last / x.p0 - 1) for x in self.legs)


@dataclass
class BasketDeps:
    """Источники данных (в тестах подменяются)."""
    daily: Callable[[str], Klines]
    funding: Callable[[str, int, int], dict[int, float]]
    cap: CapUniverse
    btc_states: Callable[[], dict[str, str]]
    now_ms: Callable[[], int]


@dataclass
class BasketReport:
    lines: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    regime: str | None = None


# ───────────────────────── состояние ─────────────────────────

def load_state(cfg: BasketConfig) -> BasketState:
    file = Path(cfg.state_file)
    if not file.exists():
        return BasketState(cash=cfg.start_balance)
    raw = json.loads(file.read_text(encoding="utf-8"))
    raw["legs"] = [Leg(**x) for x in raw["legs"]]
    return BasketState(**raw)


def save_state(cfg: BasketConfig, state: BasketState) -> None:
    file = Path(cfg.state_file)
    tmp = file.with_suffix(".tmp")
    tmp.write_text(json.dumps(asdict(state), ensure_ascii=False), encoding="utf-8")
    tmp.replace(file)


# ───────────────────────── расчёт ─────────────────────────

def closes_by_day(k: Klines) -> dict[str, float]:
    return {b.day: b.c for b in k.closed}


def momentum(closes: dict[str, float], day: str, look: int) -> float | None:
    past = (date.fromisoformat(day) - timedelta(days=look)).isoformat()
    a, b = closes.get(past), closes.get(day)
    return b / a - 1 if a and b else None


def pick(moms: dict[str, float], cfg: BasketConfig) -> dict[str, float]:
    """Веса корзины (сумма |w| = 1): по edge монет с краёв, не меньше min_leg; мало монет — пусто."""
    if len(moms) < 2 * cfg.min_leg:
        return {}
    order = sorted(moms, key=lambda s: moms[s])
    k = max(cfg.min_leg, int(round(cfg.edge * len(order))))
    return {s: -0.5 / k for s in order[:k]} | {s: 0.5 / k for s in order[-k:]}


def ex_ante_vol(closes: dict[str, dict[str, float]], w: dict[str, float], day: str, look: int) -> float:
    """Дневная волатильность корзины с весами w за look дней до day включительно (только прошлое)."""
    days = [(date.fromisoformat(day) - timedelta(days=n)).isoformat() for n in range(look, -1, -1)]
    port = np.zeros(look)
    for s, x in w.items():
        px = np.array([closes[s].get(d, np.nan) for d in days], dtype=float)
        port += x * np.nan_to_num(np.diff(np.log(px)))
    return float(np.std(port))


def vt_scale(vols: list[float], cur: float, cfg: BasketConfig) -> float:
    past = st.median(vols) if vols else cur
    return min(cfg.vt_hi, max(cfg.vt_lo, past / cur if cur > 0 else 1.0))


def universe(cfg: BasketConfig, deps: BasketDeps, day: str, rep: BasketReport) -> dict[str, Klines]:
    """Альты топ-100 на day (без BTC), прошедшие фильтр панели 36 на day."""
    out = {}
    for sym in sorted(set(deps.cap.top(day, cfg.top_n)) - {BTC}):
        try:
            k = deps.daily(sym)
        except Exception as e:                         # монета без свечей — без неё
            rep.errors.append(f"{sym}: {e}")
            continue
        i = next((n for n, b in enumerate(k.closed) if b.day == day), None)
        if i is not None and liquid_enough(k.turnover, i):
            out[sym] = k
    rep.errors.extend(deps.cap.warnings)
    deps.cap.warnings.clear()
    return out


def seed_vols(cfg: BasketConfig, closes: dict[str, dict[str, float]], states: dict[str, str], day: str) -> list[float]:
    """Оценки волатильности прошлых корзин (воскресенья BULL за SEED_WEEKS недель до day) на нынешней вселенной."""
    vols = []
    for n in range(SEED_WEEKS, 0, -1):
        d = (date.fromisoformat(day) - timedelta(weeks=n)).isoformat()
        if states.get(d) != cfg.regime:
            continue
        moms = {s: m for s, c in closes.items() if (m := momentum(c, d, cfg.lookback)) is not None}
        w = pick(moms, cfg)
        if w:
            vols.append(ex_ante_vol(closes, w, d, cfg.vt_look))
    return vols


# ───────────────────────── цикл ─────────────────────────

def mark(state: BasketState, deps: BasketDeps, day: str, rep: BasketReport) -> None:
    """Переоценка ног по close дня day и фандинг с прошлой переоценки."""
    t_from = int(datetime.fromisoformat(state.last_day or day).replace(tzinfo=timezone.utc).timestamp() * 1000) + DAY
    t_to = int(datetime.fromisoformat(day).replace(tzinfo=timezone.utc).timestamp() * 1000) + DAY
    for leg in state.legs:
        try:
            px = closes_by_day(deps.daily(leg.sym)).get(day)
            rates = deps.funding(leg.sym, t_from, t_to)
        except Exception as e:                         # нет данных — нога по прошлой цене
            rep.errors.append(f"{leg.sym}: переоценка не сделана ({e})")
            continue
        if px:
            leg.last = px
        state.cash -= sum(leg.notional * leg.last / leg.p0 * r for r in rates.values())
    state.last_day = day
    state.history.append([day, round(state.value, 2)])


def close_all(state: BasketState) -> dict[str, float]:
    """Закрыть ноги по последней цене → прежние веса (для оборота)."""
    value = state.value
    old = {x.sym: x.notional * x.last / x.p0 / value for x in state.legs} if value > 0 else {}
    state.cash = value
    state.legs = []
    return old


def rebalance(cfg: BasketConfig, state: BasketState, deps: BasketDeps, day: str, rep: BasketReport) -> None:
    """Пересборка воскресенья day: закрыть, при BTC BULL — новая корзина с VT; издержки — по обороту весов."""
    states = deps.btc_states()
    rep.regime = states.get(day)
    week = state.value / state.history[-8][1] - 1 if len(state.history) >= 8 and state.legs else None
    old = close_all(state)
    new: dict[str, float] = {}
    if rep.regime == cfg.regime:
        new = build(cfg, state, deps, day, states, rep)
    w_new = {s: w for s, (w, _) in new.items()}
    turnover = sum(abs(w_new.get(s, 0.0) - old.get(s, 0.0)) for s in set(w_new) | set(old))
    state.cash -= turnover * cfg.cost * state.cash
    value = state.cash
    state.legs = [Leg(s, w * value, p, p) for s, (w, p) in new.items()] if new else []
    state.opened_day = day if new else None
    rep.lines.append(summary(cfg, state, rep.regime, week, turnover))


def build(cfg: BasketConfig, state: BasketState, deps: BasketDeps, day: str, states: dict[str, str],
          rep: BasketReport) -> dict[str, tuple[float, float]]:
    """Новая корзина → {монета: (вес от стоимости, цена входа)}."""
    uni = universe(cfg, deps, day, rep)
    closes = {s: closes_by_day(k) for s, k in uni.items()}
    moms = {s: m for s, c in closes.items() if (m := momentum(c, day, cfg.lookback)) is not None}
    w = pick(moms, cfg)
    if not w:
        rep.errors.append(f"корзина {day}: мало монет ({len(moms)}) — вне рынка")
        return {}
    if not state.vols:
        state.vols = seed_vols(cfg, closes, states, day)
    cur = ex_ante_vol(closes, w, day, cfg.vt_look)
    state.scale = vt_scale(state.vols, cur, cfg)
    state.vols.append(cur)
    return {s: (x * state.scale * cfg.gross, closes[s][day]) for s, x in w.items()}


def summary(cfg: BasketConfig, state: BasketState, regime: str | None, week: float | None, turnover: float) -> str:
    longs = sorted(x.sym for x in state.legs if x.notional > 0)
    shorts = sorted(x.sym for x in state.legs if x.notional < 0)
    head = (f"стоимость ${state.value:,.2f} (старт ${cfg.start_balance:,.0f})"
            + (f", неделя {100 * week:+.2f}%" if week is not None else ""))
    if not state.legs:
        return f"{head} | BTC {regime or '—'} — вне рынка"
    gross = sum(abs(x.notional) for x in state.legs) / state.value
    return (f"{head} | BTC {regime} | VT ×{state.scale:.2f}, брутто {100 * gross:.1f}% NAV, оборот {turnover:.2f}\n"
            f"🟢 лонг ({len(longs)}): {', '.join(longs)}\n🔴 шорт ({len(shorts)}): {', '.join(shorts)}")


def run_cycle(cfg: BasketConfig, deps: BasketDeps) -> BasketReport:
    """Последний закрытый день: переоценка; воскресенье — пересборка. Повтор того же дня ничего не меняет."""
    rep = BasketReport()
    day = datetime.fromtimestamp(deps.now_ms() / 1000 - 86_400, tz=timezone.utc).date().isoformat()
    state = load_state(cfg)
    if state.last_day == day:
        return rep
    mark(state, deps, day, rep)
    if date.fromisoformat(day).weekday() == 6:
        rebalance(cfg, state, deps, day, rep)
    save_state(cfg, state)
    return rep


def status_text(cfg: BasketConfig) -> str:
    state = load_state(cfg)
    if not state.legs:
        return f"  вне рынка | стоимость ${state.value:,.2f} | последняя переоценка {state.last_day or '—'}"
    best = sorted(state.legs, key=lambda x: -x.notional * (x.last / x.p0 - 1))
    fmt = lambda x: f"{x.sym} {100 * (x.last / x.p0 - 1):+.1f}%"   # noqa: E731
    return (f"  корзина с {state.opened_day} | стоимость ${state.value:,.2f} | VT ×{state.scale:.2f} | ног "
            f"{len(state.legs)}\n  лучшие: {', '.join(map(fmt, best[:3]))} | худшие: {', '.join(map(fmt, best[-3:]))}")
