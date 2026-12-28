"""
Шорт-сетка K на крупных монетах — BREAKOUT_SHORT_GRID_K (раунды 154j / 154q / 154r, 156h; DRY по решению владельца
19.11 «154r да»). Деньги не участвуют; в REAL — с NAV ≈ $2.5k (при $871 ордер сетки < $5).

Монеты — мажоры бота (без BTC) и места CMC 1–20 на день сигнала, фильтр панели 36 (liquid_enough).
Сигнал — GRID наоборот на закрытии дня: ATR14 ≥ 10.3% цены и close выше EMA20 на ≥ 0.58 ATR.
Вход E2: в пределах 5 дней от сигнала (считая его) день, закрывшийся ниже минимума предыдущего → старт 00:00 следующего
  дня по open часа. Монета занята (сессия не кончилась до дня старта) или уже 3 сессии — сигнал пропадает.
Сетка (движок 154j / 154r): шорт, коридор P0 × (1 − min(2a, 35%) … 1 + min(2a, 60%)), 21 уровень, плечо ×3, 14 дней;
  выход на шаг за коридором вверх (STOP) / вниз (PROFIT), ликвидация по MMR, иначе по сроку; мейкер / тейкер / фандинг
  как 154. Маржа сессии = min(5%, 1% / W) баланса, W — худший случай сессии (цена сразу за верх коридора).
Сессия пересчитывается заново от старта по часовым свечам каждый час; итог закрытой — в баланс.
Состояние — JSON-файл модуля (state_file).
"""
from __future__ import annotations

import json
import math
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from breakout.config import CRYPTO_MAJORS, ShortGridConfig
from breakout.indicators import Bar, atr_sma, ema
from breakout.ladder import GRID_ATR_MIN, GRID_EXT20_MAX
from breakout.universe import CapUniverse, Klines, liquid_enough

HOUR, DAY = 3_600_000, 86_400_000
LEVELS, MAKER, TAKER, MMR, FUND_8H = 21, 0.0002, 0.00055, 0.005, 0.0001


@dataclass
class Pending:
    sym: str
    signal_day: str
    atr_pct: float


@dataclass
class GridSession:
    sym: str
    start: int
    lo_h: float
    hi_h: float
    margin: float
    end: int | None = None
    reason: str | None = None
    result: float | None = None        # итог на маржу (−1 … )
    mark: float = 0.0                  # «если закрыть сейчас» на маржу


@dataclass
class ShortGridState:
    balance: float
    pending: list[Pending] = field(default_factory=list)
    sessions: list[GridSession] = field(default_factory=list)
    last_day: str | None = None


@dataclass
class ShortGridDeps:
    hourly: Callable[[str], Klines]
    daily: Callable[[str], Klines]
    cap: CapUniverse
    now_ms: Callable[[], int]


@dataclass
class ShortGridReport:
    lines: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


# ───────────────────────── состояние ─────────────────────────

def load_state(cfg: ShortGridConfig) -> ShortGridState:
    file = Path(cfg.state_file)
    if not file.exists():
        return ShortGridState(cfg.start_balance)
    raw = json.loads(file.read_text(encoding="utf-8"))
    raw["pending"] = [Pending(**x) for x in raw["pending"]]
    raw["sessions"] = [GridSession(**x) for x in raw["sessions"]]
    return ShortGridState(**raw)


def save_state(cfg: ShortGridConfig, state: ShortGridState) -> None:
    file = Path(cfg.state_file)
    tmp = file.with_suffix(".tmp")
    tmp.write_text(json.dumps(asdict(state), ensure_ascii=False), encoding="utf-8")
    tmp.replace(file)


# ───────────────────────── движок шорт-сетки (154j / 154r) ─────────────────────────

def _path(b: Bar) -> tuple[float, ...]:
    return (b.o, b.l, b.h, b.c) if b.c >= b.o else (b.o, b.h, b.l, b.c)


def run_session(bars: list[Bar], lo_h: float, hi_h: float, lev: int, max_hours: int) -> tuple[str | None, int, float]:
    """Шорт-сетка с open первого бара → (причина или None — идёт, время выхода / последнего бара, итог на маржу)."""
    p0 = bars[0].o
    lo, hi = p0 * (1 - lo_h), p0 * (1 + hi_h)
    step = (hi - lo) / (LEVELS - 1)
    up_exit, down_exit, top = hi + step, lo - step, LEVELS - 2
    q = lev / sum(lo + step * i for i in range(LEVELS))
    held = [lo + step * c < p0 for c in range(LEVELS - 1)]
    qty = q * sum(held)
    proceeds = qty * p0
    cash, pnl, last = -proceeds * TAKER, 0.0, p0
    for n, b in enumerate(bars[:max_hours]):
        for raw in _path(b):
            px = min(max(raw, down_exit), up_exit)
            if px > last:
                for m in range(max(1, math.floor((last - lo) / step) + 1), min(top + 1, math.floor((px - lo) / step + 1e-12)) + 1):
                    if not held[m - 1]:
                        lv = lo + step * m
                        held[m - 1], qty, proceeds, cash = True, qty + q, proceeds + q * lv, cash - q * lv * MAKER
            elif px < last:
                for c in range(max(0, math.ceil((px - lo) / step - 1e-12)), min(top, math.ceil((last - lo) / step) - 1) + 1):
                    if held[c] and qty > 0:
                        lv, avg = lo + step * c, proceeds / qty
                        held[c], pnl = False, pnl + q * (avg - lv)
                        qty, proceeds, cash = qty - q, proceeds - q * avg, cash - q * lv * MAKER
            last = px
            value = qty * px
            if qty > 0 and 1.0 + pnl + cash + proceeds - value <= MMR * value:
                return "LIQ", b.t + HOUR, -1.0
            if px >= up_exit or px <= down_exit:
                now = pnl + cash + (proceeds - value) - value * TAKER
                return ("STOP" if px >= up_exit else "PROFIT"), b.t + HOUR, max(now, -1.0)
        cash -= qty * b.c * FUND_8H / 8
        now = max(pnl + cash + (proceeds - qty * b.c) - qty * b.c * TAKER, -1.0)
        if n == max_hours - 1:
            return "TIME", b.t + HOUR, now
    return None, (bars[-1].t + HOUR if bars else 0), now if bars else 0.0


def worst(lo_h: float, hi_h: float, lev: int) -> float:
    """Худший случай сессии (154j.worst): цена от старта сразу на шаг выше верха коридора."""
    stop = 1 + hi_h + (lo_h + hi_h) / (LEVELS - 1)
    _, _, res = run_session([Bar(0, "w", 1.0, stop * 1.001, 1.0, stop * 1.001)], lo_h, hi_h, lev, 1)
    return -min(res, 0.0)


# ───────────────────────── сигналы и вход ─────────────────────────

def bar_index(d1: Klines, day: str) -> int | None:
    return next((k for k in range(len(d1.closed) - 1, -1, -1) if d1.closed[k].day == day), None)


def short_candidate(d1: Klines, day: str) -> float | None:
    """GRID наоборот на закрытии дня day → ATR% или None (фильтр панели 36 внутри)."""
    i = bar_index(d1, day)
    if i is None or not liquid_enough(d1.turnover, i):
        return None
    bars = d1.closed[:i + 1]
    a, e20 = atr_sma(bars, 14)[i], ema([b.c for b in bars], 20)[i]
    if a is None or a <= 0 or e20 is None:
        return None
    atr_pct, ext20 = a / bars[i].c, (bars[i].c - e20) / a
    return atr_pct if atr_pct >= GRID_ATR_MIN and ext20 >= -GRID_EXT20_MAX else None


def e2_today(d1: Klines, day: str) -> bool:
    i = bar_index(d1, day)
    return i is not None and i > 0 and d1.closed[i].c < d1.closed[i - 1].l


def eligible(cfg: ShortGridConfig, deps: ShortGridDeps, day: str) -> list[str]:
    top = deps.cap.top(day, cfg.top_rank)
    return sorted((set(top) | set(CRYPTO_MAJORS)) - {"BTC"})


def collect_signals(cfg: ShortGridConfig, state: ShortGridState, deps: ShortGridDeps, day: str,
                    rep: ShortGridReport) -> dict[str, Klines]:
    """Сигналы дня day → в ожидание входа; → дневки монет (для проверки E2)."""
    books: dict[str, Klines] = {}
    for sym in eligible(cfg, deps, day):
        try:
            books[sym] = deps.daily(sym)
        except Exception as e:                         # монета без дневок — без сигнала
            rep.errors.append(f"{sym}: {e}")
            continue
        a = short_candidate(books[sym], day)
        if a is not None:
            state.pending.append(Pending(sym, day, a))
    rep.errors.extend(deps.cap.warnings)
    deps.cap.warnings.clear()
    return books


def start_sessions(cfg: ShortGridConfig, state: ShortGridState, deps: ShortGridDeps, day: str,
                   books: dict[str, Klines], rep: ShortGridReport) -> None:
    """Ожидающие сигналы: E2 в день day → старт завтра (монета свободна, сессий < max); срок ожидания — wait_days."""
    start = int(datetime.fromisoformat(day).replace(tzinfo=timezone.utc).timestamp() * 1000) + DAY
    keep = []
    for p in state.pending:
        if (date.fromisoformat(day) - date.fromisoformat(p.signal_day)).days > cfg.wait_days:
            continue
        try:
            d1 = books[p.sym] if p.sym in books else deps.daily(p.sym)
        except Exception as e:                         # нет дневок — ждём следующего дня
            rep.errors.append(f"{p.sym}: {e}")
            keep.append(p)
            continue
        if not e2_today(d1, day):
            keep.append(p)
            continue
        busy = any(s.sym == p.sym and (s.end is None or (s.end // DAY + 1) * DAY > start) for s in state.sessions)
        live = sum(s.end is None for s in state.sessions)
        if busy or live >= cfg.max_sessions:
            continue
        lo_h = min(cfg.corridor_atr * p.atr_pct, cfg.lo_cap)
        hi_h = min(cfg.corridor_atr * p.atr_pct, cfg.hi_cap)
        margin = state.balance * min(cfg.nav_cap, cfg.budget / worst(lo_h, hi_h, cfg.leverage))
        state.sessions.append(GridSession(p.sym, start, lo_h, hi_h, margin))
        rep.lines.append(f"🔴 шорт-сетка {p.sym} со старта {datetime.fromtimestamp(start / 1000, tz=timezone.utc):%d.%m} "
                         f"00:00 UTC | коридор −{100 * lo_h:.0f}% / +{100 * hi_h:.0f}% | маржа ${margin:.2f} (×{cfg.leverage})")
    state.pending = keep


def step_sessions(cfg: ShortGridConfig, state: ShortGridState, deps: ShortGridDeps, rep: ShortGridReport) -> None:
    """Открытые сессии → пересчёт по закрытым часам; закрытая — итог в баланс."""
    for s in state.sessions:
        if s.end is not None:
            continue
        try:
            bars = [b for b in deps.hourly(s.sym).closed if b.t >= s.start]
        except Exception as e:
            rep.errors.append(f"{s.sym}: часовки не получены ({e})")
            continue
        if not bars or bars[0].t != s.start:
            continue
        why, t_end, res = run_session(bars, s.lo_h, s.hi_h, cfg.leverage, cfg.days * 24)
        s.mark = res
        if why is not None:
            s.end, s.reason, s.result = t_end, why, res
            state.balance += s.margin * res
            mark = "✅" if res > 0 else "❌"
            rep.lines.append(f"{mark} шорт-сетка {s.sym} закрыта ({why}) | {100 * res:+.1f}% маржи | ${s.margin * res:+.2f}")


def run_cycle(cfg: ShortGridConfig, deps: ShortGridDeps) -> ShortGridReport:
    rep = ShortGridReport()
    state = load_state(cfg)
    day = datetime.fromtimestamp(deps.now_ms() / 1000 - 86_400, tz=timezone.utc).date().isoformat()
    step_sessions(cfg, state, deps, rep)
    if state.last_day != day:
        books = collect_signals(cfg, state, deps, day, rep)
        start_sessions(cfg, state, deps, day, books, rep)
        state.last_day = day
    save_state(cfg, state)
    return rep


def status_text(cfg: ShortGridConfig) -> str:
    state = load_state(cfg)
    live = [s for s in state.sessions if s.end is None]
    done = [s.result for s in state.sessions if s.result is not None]
    lines = [f"  баланс ${state.balance:,.2f} (старт ${cfg.start_balance:,.0f}) | сессий {len(live)}/{cfg.max_sessions} | "
             f"ждут входа {len(state.pending)} | закрыто {len(done)}"
             + (f", средняя {100 * sum(done) / len(done):+.1f}% маржи" if done else "")]
    lines += [f"  🔴 {s.sym} с {datetime.fromtimestamp(s.start / 1000, tz=timezone.utc):%d.%m} | сейчас {100 * s.mark:+.1f}% "
              f"маржи ${s.margin:.2f}" for s in live]
    return "\n".join(lines)
