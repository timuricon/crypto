"""
Месячная корзина акций «сильные против слабых» STOCK_XSEC (раунд 173: шаг 1 прошёл — Sharpe 0.77, β +0.02, p 0.001;
шаг 2 — в счёт J не прошёл: Δ +0.05 [−0.11; +0.22]; DRY по решению владельца 26.11). DRY-наблюдение, в REAL не идёт.

Правила (как scripts/xsec_stock_173.py):
  вселенная — токены акций бота (карта тикеров → дневки Yahoo), без обёрток с плечом, дублей экспозиции и обратных ETF
  (config.XSEC_EXCLUDED); у бумаги ≥ 250 торговых дней истории на день сигнала;
  сигнал — последний торговый день месяца по календарю QQQ (close); пересборка — по open первого торгового дня месяца;
  ранг = close[t−21] / close[t−126] − 1 − β60 × то же у QQQ; β60 и волатильность 28 дней — по дневным доходностям;
  лонг — верхние 10% по рангу, шорт — нижние 10% (не меньше min_leg в ноге); веса обратно волатильности (множитель к
  среднему 0.5…1.5), сумма весов ноги 1; шорт-нога × k = β_лонг / β_шорт (0.5…2);
  брутто корзины gross × стоимость: лонг-нога gross / (1 + k), шорт-нога k × gross / (1 + k);
  издержки — cost на сторону от номинала (вход и выход), фандинг — фактический Bybit по токену (лонг платит
  положительный).
Переоценка — по close каждого торгового дня; первый запуск только запоминает день (корзина — с ближайшей смены месяца).
Отчёт в Telegram — при пересборке. Состояние — JSON (state_file).
"""
from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path

import numpy as np

from breakout.config import XSEC_EXCLUDED, StockXsecConfig
from breakout.indicators import Bar

DAY = 86_400_000
MARKET = "QQQ"


@dataclass
class XLeg:
    sym: str
    notional: float            # $ со знаком (лонг > 0)
    p0: float
    last: float


@dataclass
class XState:
    cash: float
    legs: list[XLeg] = field(default_factory=list)
    opened_day: str | None = None
    last_day: str | None = None
    k: float = 1.0
    start_value: float = 0.0                            # стоимость после входа (итог месяца)
    history: list[list] = field(default_factory=list)   # [день, стоимость]

    @property
    def value(self) -> float:
        return self.cash + sum(x.notional * (x.last / x.p0 - 1) for x in self.legs)


@dataclass
class XDeps:
    """Источники данных (в тестах подменяются)."""
    bars: Callable[[str], list[Bar]]                      # тикер Yahoo → закрытые дневки
    universe: Callable[[], dict[str, str]]                # токен → тикер Yahoo
    funding: Callable[[str, int, int], dict[int, float]]    # токен, с, по (мс) → {время: ставка}


@dataclass
class XReport:
    lines: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


# ───────────────────────── состояние ─────────────────────────

def load_state(cfg: StockXsecConfig) -> XState:
    file = Path(cfg.state_file)
    if not file.exists():
        return XState(cash=cfg.start_balance)
    raw = json.loads(file.read_text(encoding="utf-8"))
    raw["legs"] = [XLeg(**x) for x in raw["legs"]]
    return XState(**raw)


def save_state(cfg: StockXsecConfig, state: XState) -> None:
    file = Path(cfg.state_file)
    tmp = file.with_suffix(".tmp")
    tmp.write_text(json.dumps(asdict(state), ensure_ascii=False), encoding="utf-8")
    tmp.replace(file)


# ───────────────────────── расчёт ─────────────────────────

def ohlc_by_day(bars: list[Bar]) -> dict[str, tuple[float, float]]:
    return {b.day: (b.o, b.c) for b in bars}


def series(px: dict[str, tuple[float, float]], days: list[str]) -> np.ndarray:
    return np.array([px[d][1] if d in px else np.nan for d in days])


def returns(c: np.ndarray) -> np.ndarray:
    return np.r_[np.nan, c[1:] / c[:-1] - 1]


def beta(r: np.ndarray, qr: np.ndarray, n: int) -> float:
    a, b = r[-n:], qr[-n:]
    ok = np.isfinite(a) & np.isfinite(b)
    if ok.sum() < 40 or np.var(b[ok]) == 0:
        return float("nan")
    return float(np.cov(a[ok], b[ok])[0, 1] / np.var(b[ok], ddof=1))


def book(cfg: StockXsecConfig, prices: dict[str, dict[str, tuple[float, float]]], q: dict[str, tuple[float, float]],
         days: list[str]) -> list[tuple[str, float, float, float]]:
    """(токен, ранг, β, волатильность) у бумаг с историей ≥ history дней на последний день days."""
    qc = series(q, days)
    qr = returns(qc)
    q_mom = qc[-1 - cfg.skip] / qc[-1 - cfg.look] - 1
    out = []
    for sym, px in prices.items():
        c = series(px, days)
        if np.isnan(c[-1]) or np.isnan(c[-1 - cfg.skip]) or np.isnan(c[-1 - cfg.look]) or np.isnan(c[-cfg.history]):
            continue
        r = returns(c)
        b = beta(r, qr, cfg.beta_days)
        vol = float(np.nanstd(r[-cfg.vol_days:]))
        if np.isfinite(b) and vol > 0:
            out.append((sym, float(c[-1 - cfg.skip] / c[-1 - cfg.look] - 1 - b * q_mom), b, vol))
    return out


def weights(rows: list[tuple[str, float, float, float]], cfg: StockXsecConfig) -> dict[str, float]:
    inv = np.array([1 / r[3] for r in rows])
    w = np.clip(inv / inv.mean(), cfg.w_lo, cfg.w_hi)
    w = w / w.sum()
    return {r[0]: float(x) for r, x in zip(rows, w)}


def target(cfg: StockXsecConfig, rows: list[tuple[str, float, float, float]]) -> tuple[dict[str, float], float]:
    """Доли от стоимости со знаком и масштаб шорт-ноги k; мало бумаг — пусто."""
    n = int(len(rows) * cfg.quant)
    if n < cfg.min_leg:
        return {}, 1.0
    order = sorted(rows, key=lambda r: r[1])
    longs, shorts = order[-n:], order[:n]
    wl, ws = weights(longs, cfg), weights(shorts, cfg)
    bl = sum(wl[r[0]] * r[2] for r in longs)
    bs = sum(ws[r[0]] * r[2] for r in shorts)
    k = float(np.clip(bl / bs, cfg.b_lo, cfg.b_hi)) if bs > 0 else 1.0
    lg, sg = cfg.gross / (1 + k), k * cfg.gross / (1 + k)
    return {s: lg * w for s, w in wl.items()} | {s: -sg * w for s, w in ws.items()}, k


# ───────────────────────── цикл ─────────────────────────

def day_ms(day: str) -> int:
    return int(datetime.fromisoformat(day).replace(tzinfo=timezone.utc).timestamp() * 1000)


def mark(state: XState, prices: dict[str, dict[str, tuple[float, float]]], deps: XDeps, day: str,
         rep: XReport) -> None:
    """Переоценка ног по close дня и фандинг Bybit с прошлой переоценки."""
    t_from = day_ms(state.last_day) + DAY if state.last_day else day_ms(day)
    t_to = day_ms(day) + DAY
    for leg in state.legs:
        px = prices.get(leg.sym, {}).get(day)
        if px:
            leg.last = px[1]
        try:
            rates = deps.funding(leg.sym, t_from, t_to)
        except Exception as e:                         # нет фандинга — без него, в ошибки
            rep.errors.append(f"{leg.sym}: фандинг не получен ({e})")
            continue
        state.cash -= sum(leg.notional * leg.last / leg.p0 * r for r in rates.values())
    state.last_day = day
    state.history.append([day, round(state.value, 2)])


def rebalance(cfg: StockXsecConfig, state: XState, prices: dict[str, dict[str, tuple[float, float]]],
              q: dict[str, tuple[float, float]], days: list[str], day: str, rep: XReport) -> None:
    """Пересборка по open дня day по сигналу на закрытии предыдущего торгового дня."""
    had = bool(state.legs) and state.start_value > 0
    for leg in state.legs:                             # выход по open дня (нет цены — по последней)
        o = prices.get(leg.sym, {}).get(day, (leg.last, leg.last))[0]
        state.cash += leg.notional * (o / leg.p0 - 1) - abs(leg.notional * o / leg.p0) * cfg.cost
    state.legs = []
    month = state.cash / state.start_value - 1 if had else None    # месяц с выходом и издержками
    sig_days = days[:days.index(day)]
    if len(sig_days) < cfg.history:
        rep.errors.append(f"пересборка {day}: истории QQQ мало ({len(sig_days)} дн.)")
        return
    rows = book(cfg, prices, q, sig_days)
    w, k = target(cfg, rows)
    if not w:
        rep.errors.append(f"пересборка {day}: мало бумаг ({len(rows)}) — вне рынка")
        rep.lines.append(summary(cfg, state, month))
        return
    value = state.value
    for s, x in w.items():
        o = prices[s].get(day, (None, None))[0]
        if not o:
            rep.errors.append(f"{s}: нет open {day} — без бумаги")
            continue
        state.legs.append(XLeg(s, x * value, o, o))
        state.cash -= abs(x * value) * cfg.cost
    state.opened_day, state.k, state.start_value = day, k, state.value
    rep.lines.append(summary(cfg, state, month))


def summary(cfg: StockXsecConfig, state: XState, month: float | None) -> str:
    head = (f"стоимость ${state.value:,.2f} (старт ${cfg.start_balance:,.0f})"
            + (f", прошлый месяц {100 * month:+.2f}%" if month is not None else ""))
    if not state.legs:
        return f"{head} | вне рынка"
    longs = sorted(x.sym for x in state.legs if x.notional > 0)
    shorts = sorted(x.sym for x in state.legs if x.notional < 0)
    gross = sum(abs(x.notional) for x in state.legs) / state.value
    return (f"{head} | брутто {100 * gross:.1f}% NAV, шорт-нога × {state.k:.2f}\n"
            f"🟢 лонг ({len(longs)}): {', '.join(longs)}\n🔴 шорт ({len(shorts)}): {', '.join(shorts)}")


def load_prices(deps: XDeps, syms: dict[str, str], rep: XReport) -> dict[str, dict[str, tuple[float, float]]]:
    out = {}
    for sym, yf_sym in syms.items():
        try:
            out[sym] = ohlc_by_day(deps.bars(yf_sym))
        except Exception as e:                         # тикер без данных — без него
            rep.errors.append(f"{sym}: {e}")
    return out


def run_cycle(cfg: StockXsecConfig, deps: XDeps) -> XReport:
    """Новые закрытые торговые дни (по QQQ): смена месяца — пересборка по open, затем переоценка по close."""
    rep = XReport()
    q = ohlc_by_day(deps.bars(MARKET))
    days = sorted(q)
    state = load_state(cfg)
    if not days or state.last_day == days[-1]:
        return rep
    if state.last_day is None:                         # первый запуск: ждём смены месяца
        state.last_day = days[-1]
        state.history.append([days[-1], round(state.value, 2)])
        save_state(cfg, state)
        return rep
    new = [d for d in days if d > state.last_day]
    uni = {s: y for s, y in deps.universe().items() if s not in XSEC_EXCLUDED}
    turn = any(d[:7] != prev[:7] for prev, d in zip([state.last_day, *new[:-1]], new))
    syms = uni if turn else {s: uni[s] for s in {x.sym for x in state.legs} if s in uni}
    prices = load_prices(deps, syms, rep)
    for d in new:
        if d[:7] != state.last_day[:7]:
            rebalance(cfg, state, prices, q, days, d, rep)
        mark(state, prices, deps, d, rep)
    save_state(cfg, state)
    return rep


def status_text(cfg: StockXsecConfig) -> str:
    state = load_state(cfg)
    if not state.legs:
        return (f"  вне рынка | стоимость ${state.value:,.2f} | последняя переоценка {state.last_day or '—'} "
                f"(корзина — с первого торгового дня месяца)")
    best = sorted(state.legs, key=lambda x: -x.notional * (x.last / x.p0 - 1))
    fmt = lambda x: f"{x.sym} {100 * (x.last / x.p0 - 1):+.1f}%"   # noqa: E731
    return (f"  корзина с {state.opened_day} | стоимость ${state.value:,.2f} | ног {len(state.legs)}, шорт × "
            f"{state.k:.2f}\n  лучшие: {', '.join(map(fmt, best[:3]))} | худшие: {', '.join(map(fmt, best[-3:]))}")
