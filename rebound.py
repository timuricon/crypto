"""
Лонг после выхода лонг-сетки вниз при пачке таких выходов — GRID_REBOUND_LONG (раунды 154n / 154s / 154u, правило N10;
DRY-наблюдение по решению владельца 20.11). Деньги не участвуют; оценка — вперёд перед REAL.

Учитель — сетка 154d / 154i «низ 2 ATR ×5 E0 X0» на каждой монете панели (альты топ-100 на день + CRYPTO_MAJORS):
  сигнал RANGE7 на закрытии дня (ladder_runner.grid_candidate: ATR14 ≥ 10.3% и close ниже EMA20 на ≥ 0.58 ATR, фильтр
  панели 36) → старт 00:00 следующего дня по open часа; коридор P0 × (1 − min(2a, 60%) … 1 + min(2a, 35%)), 21 уровень,
  плечо ×5, 14 дней; одна сессия на монету, следующая — со дня после выключения. Сессия считается заново по часовым
  свечам от старта (движок grid_improve_154i.session: выход на шаг за коридором, ликвидация по MMR, фандинг
  0.01% / 8 ч). Совпадение с движком исследования проверено на 400 случайных путях (тест в песочнице 24.11).
Событие — выход сессии вниз (DOWN) или ликвидация (LIQ). По каждому событию — сделка-тень: лонг по open часа после
  выхода, стоп = вход × (1 − 1.5 × a), a = верх коридора / 2 (ATR% сессии), выход — стоп (по low, гэп — по open) или
  close через 14 дней; R = (выход / вход − 1 − 0.3%) / (1.5 a).
Реальная (DRY) сделка — та же, если за 24 ч до входа включительно на панели ≥ 10 событий (N10), открыто < 10, монета не
  занята; риск 0.3% виртуального баланса, позиция ≤ 5% баланса. Тени — все события (проверка правила N10 вперёд).
Состояние — JSON-файл модуля (state_file); цикл — раз в час после закрытия часа.
"""
from __future__ import annotations

import json
import math
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from breakout.config import CRYPTO_MAJORS, DEPTH_MULTS, ReboundConfig
from breakout.indicators import Bar, depth_mult, move_7d
from breakout.universe import CapUniverse, Klines

HOUR, DAY = 3_600_000, 86_400_000
LEVELS, MAKER, TAKER, MMR, FUND_8H = 21, 0.0002, 0.00055, 0.005, 0.0001
LO_CAP, HI_CAP, CORRIDOR_ATR, LEVERAGE, SESSION_HOURS = 0.60, 0.35, 2.0, 5, 14 * 24
KEEP_MS = 30 * DAY


@dataclass
class Session:
    sym: str
    start: int
    lo_h: float
    hi_h: float
    end: int | None = None
    reason: str | None = None


@dataclass
class Trade:
    sym: str
    event_end: int
    real: bool
    entry_ts: int
    entry: float
    stop: float
    stop_frac: float
    risk_cash: float = 0.0
    exit_ts: int | None = None
    exit_price: float | None = None
    reason: str | None = None
    r: float | None = None
    mult: float = 1.0                      # 180: множитель размера по ходу 7 дней
    move7: float | None = None
    risk_flat: float = 0.0                 # риск той же сделки без множителя (сравнение «как было бы»)


@dataclass
class ReboundState:
    balance: float
    balance_flat: float | None = None      # тот же модуль без размера по глубине (180)
    sessions: dict[str, Session] = field(default_factory=dict)      # последняя сессия монеты
    events: list[list] = field(default_factory=list)                 # [монета, время выхода, причина]
    trades: list[Trade] = field(default_factory=list)
    last_day: str | None = None


@dataclass
class ReboundDeps:
    hourly: Callable[[str], Klines]
    daily: Callable[[str], Klines]
    cap: CapUniverse
    candidate: Callable[[Klines, str], tuple[float, float] | None]   # ladder_runner.grid_candidate
    now_ms: Callable[[], int]


@dataclass
class ReboundReport:
    lines: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


# ───────────────────────── состояние ─────────────────────────

def load_state(cfg: ReboundConfig) -> ReboundState:
    file = Path(cfg.state_file)
    if not file.exists():
        return ReboundState(cfg.start_balance, cfg.start_balance)
    raw = json.loads(file.read_text(encoding="utf-8"))
    raw["sessions"] = {k: Session(**v) for k, v in raw["sessions"].items()}
    raw["trades"] = [Trade(**x) for x in raw["trades"]]
    state = ReboundState(**raw)
    if state.balance_flat is None:                 # файл до 180: сравнение начинается с нынешнего баланса
        state.balance_flat = state.balance
    for x in state.trades:
        if x.real and x.risk_flat == 0.0 and x.mult == 1.0:
            x.risk_flat = x.risk_cash
    return state


def save_state(cfg: ReboundConfig, state: ReboundState) -> None:
    file = Path(cfg.state_file)
    tmp = file.with_suffix(".tmp")
    tmp.write_text(json.dumps(asdict(state), ensure_ascii=False), encoding="utf-8")
    tmp.replace(file)


# ───────────────────────── учитель: сессия сетки ─────────────────────────

def _path(b: Bar) -> tuple[float, ...]:
    return (b.o, b.l, b.h, b.c) if b.c >= b.o else (b.o, b.h, b.l, b.c)


def grid_exit(bars: list[Bar], lo_h: float, hi_h: float) -> tuple[str, int] | None:
    """Лонг-сетка с open первого бара (как grid_improve_154i.session, выход X0) → (DOWN / UP / LIQ / TIME, время выхода)
    или None — сессия ещё идёт."""
    p0 = bars[0].o
    lo, hi = p0 * (1 - lo_h), p0 * (1 + hi_h)
    step = (hi - lo) / (LEVELS - 1)
    up_exit, down_exit, top = hi + step, lo - step, LEVELS - 2
    q = LEVERAGE / sum(lo + step * i for i in range(LEVELS))
    held = [lo + step * (i + 1) > p0 for i in range(LEVELS - 1)]
    qty = q * sum(held)
    cost, cash, pnl, last = qty * p0, -qty * p0 * TAKER, 0.0, p0
    for n, b in enumerate(bars[:SESSION_HOURS]):
        for raw in _path(b):
            px = min(max(raw, down_exit), up_exit)
            if px < last:
                for i in range(max(0, math.ceil((px - lo) / step - 1e-12)), min(top, math.ceil((last - lo) / step) - 1) + 1):
                    if not held[i]:
                        held[i], qty, cost, cash = True, qty + q, cost + q * (lo + step * i), cash - q * (lo + step * i) * MAKER
            elif px > last:
                for i1 in range(max(1, math.floor((last - lo) / step) + 1), min(top + 1, math.floor((px - lo) / step)) + 1):
                    if held[i1 - 1] and qty > 0:
                        lv, avg = lo + step * i1, cost / qty
                        held[i1 - 1], pnl = False, pnl + q * (lv - avg)
                        qty, cost, cash = qty - q, cost - q * avg, cash - q * lv * MAKER
            last = px
            value = qty * px
            if qty > 0 and 1.0 + pnl + cash + value - cost <= MMR * value:
                return "LIQ", b.t + HOUR
            if px >= up_exit or px <= down_exit:
                return ("UP" if px >= up_exit else "DOWN"), b.t + HOUR
        cash -= qty * b.c * FUND_8H / 8                  # фандинг как в 154: средняя ставка каждый час
        if n == SESSION_HOURS - 1:
            return "TIME", b.t + HOUR
    return None


def panel(deps: ReboundDeps, day: str, cfg: ReboundConfig) -> list[str]:
    return sorted(set(deps.cap.top(day, cfg.top_n)) | set(CRYPTO_MAJORS))


def start_sessions(cfg: ReboundConfig, state: ReboundState, deps: ReboundDeps, day: str, rep: ReboundReport) -> None:
    """Сигналы RANGE7 на закрытии дня day → сессии учителя со старта следующего дня (монета свободна)."""
    start = int(datetime.fromisoformat(day).replace(tzinfo=timezone.utc).timestamp() * 1000) + DAY
    for sym in panel(deps, day, cfg):
        old = state.sessions.get(sym)
        if old is not None and (old.end is None or (old.end // DAY + 1) * DAY > start):
            continue
        try:
            cand = deps.candidate(deps.daily(sym), day)
        except Exception as e:                         # нет дневок — монета без сигнала
            rep.errors.append(f"{sym}: {e}")
            continue
        if cand is not None:
            a = cand[0]
            state.sessions[sym] = Session(sym, start, min(CORRIDOR_ATR * a, LO_CAP), min(CORRIDOR_ATR * a, HI_CAP))
    rep.errors.extend(deps.cap.warnings)
    deps.cap.warnings.clear()


def step_sessions(state: ReboundState, deps: ReboundDeps, rep: ReboundReport) -> None:
    """Открытые сессии → пересчёт по закрытым часам от старта; выход вниз / ликвидация — событие."""
    for s in state.sessions.values():
        if s.end is not None:
            continue
        try:
            bars = [b for b in deps.hourly(s.sym).closed if b.t >= s.start]
        except Exception as e:
            rep.errors.append(f"{s.sym}: часовки не получены ({e})")
            continue
        if not bars or bars[0].t != s.start:
            continue
        done = grid_exit(bars, s.lo_h, s.hi_h)
        if done is not None:
            s.reason, s.end = done
            if s.reason in ("DOWN", "LIQ"):
                state.events.append([s.sym, s.end, s.reason])


# ───────────────────────── сделки ─────────────────────────

def cluster(state: ReboundState, t: int) -> int:
    return sum(1 for _, end, _ in state.events if t - DAY < end <= t)


def open_trades(cfg: ReboundConfig, state: ReboundState, deps: ReboundDeps, rep: ReboundReport) -> None:
    """Каждое новое событие → тень; реальная — при N10, свободном месте и монете без позиции."""
    seen = {(x.sym, x.event_end) for x in state.trades}
    for sym, end, _ in sorted(state.events, key=lambda e: e[1]):
        if (sym, end) in seen:
            continue
        try:
            k = deps.hourly(sym)
        except Exception as e:
            rep.errors.append(f"{sym}: часовки не получены ({e})")
            continue
        bar = next((b for b in [*k.closed, *([k.forming] if k.forming else [])] if b.t == end), None)
        if bar is None:
            continue
        s = state.sessions.get(sym)
        frac = cfg.stop_atr * (s.hi_h / CORRIDOR_ATR if s else 0.0)
        if frac <= 0:
            continue
        live = [x for x in state.trades if x.real and x.exit_ts is None]
        real = (cluster(state, end) >= cfg.cluster_n and len(live) < cfg.max_positions
                and all(x.sym != sym for x in live))
        move, mult = depth_of(cfg, deps, sym, end, rep)
        risk = min(state.balance * cfg.risk_pct * mult, state.balance * cfg.nav_cap * frac) if real else 0.0
        flat = min(state.balance_flat * cfg.risk_pct, state.balance_flat * cfg.nav_cap * frac) if real else 0.0
        state.trades.append(Trade(sym, end, real, end, bar.o, bar.o * (1 - frac), frac, risk, mult=mult, move7=move,
                                  risk_flat=flat))
        seen.add((sym, end))
        if real:
            depth = "" if move is None else f" | ход 7 дн. {move:+.1%} → размер ×{mult:g}"
            rep.lines.append(f"🟢 {sym} лонг @ {bar.o:.6g} | стоп {bar.o * (1 - frac):.6g} (−{100 * frac:.1f}%) | "
                             f"событий за 24 ч {cluster(state, end)} | риск ${risk:.2f}{depth}")


def depth_of(cfg: ReboundConfig, deps: ReboundDeps, sym: str, entry_ts: int,
             rep: ReboundReport) -> tuple[float | None, float]:
    """Ход 7 дней к закрытию дня перед входом и множитель размера (180); дневок нет — ×1 и запись в ошибки."""
    if cfg.depth_cuts is None:
        return None, 1.0
    day = datetime.fromtimestamp((entry_ts // DAY - 1) * DAY / 1000, tz=timezone.utc).date().isoformat()
    try:
        move = move_7d(deps.daily(sym).closed, day)
    except Exception as e:
        rep.errors.append(f"{sym}: дневки для размера не получены ({e})")
        return None, 1.0
    return move, depth_mult(move, cfg.depth_cuts, DEPTH_MULTS)


def manage_trades(cfg: ReboundConfig, state: ReboundState, deps: ReboundDeps, rep: ReboundReport) -> None:
    """Стоп по low (гэп — по open) и выход по close через hold_days; реальные меняют баланс."""
    for x in state.trades:
        if x.exit_ts is not None:
            continue
        try:
            bars = [b for b in deps.hourly(x.sym).closed if b.t >= x.entry_ts]
        except Exception as e:
            rep.errors.append(f"{x.sym}: часовки не получены ({e})")
            continue
        for n, b in enumerate(bars):
            if b.l <= x.stop:
                close(x, b.t + HOUR, min(x.stop, b.o), "STOP")
                break
            if n == cfg.hold_days * 24 - 1:
                close(x, b.t + HOUR, b.c, "TIME")
                break
        if x.exit_ts is not None and x.real:
            state.balance += x.risk_cash * x.r
            state.balance_flat += x.risk_flat * x.r
            mark = "✅" if x.r > 0 else "❌"
            rep.lines.append(f"{mark} {x.sym} закрыт ({x.reason}) {x.r:+.2f}R | ${x.risk_cash * x.r:+.2f}")


def close(x: Trade, ts: int, price: float, reason: str) -> None:
    x.exit_ts, x.exit_price, x.reason = ts, price, reason
    x.r = (price / x.entry - 1 - 0.003) / x.stop_frac


def run_cycle(cfg: ReboundConfig, deps: ReboundDeps) -> ReboundReport:
    rep = ReboundReport()
    now = deps.now_ms()
    state = load_state(cfg)
    day = datetime.fromtimestamp(now / 1000 - 86_400, tz=timezone.utc).date().isoformat()
    if state.last_day != day:
        start_sessions(cfg, state, deps, day, rep)
        state.last_day = day
    step_sessions(state, deps, rep)
    open_trades(cfg, state, deps, rep)
    manage_trades(cfg, state, deps, rep)
    prune(state, now)
    save_state(cfg, state)
    return rep


def prune(state: ReboundState, now: int) -> None:
    """Старые события и закрытые сессии — из файла (сделки остаются для итогов)."""
    state.events = [e for e in state.events if now - e[1] <= KEEP_MS]
    state.sessions = {k: s for k, s in state.sessions.items() if s.end is None or now - s.end <= KEEP_MS}


def summary(xs: list[Trade]) -> str:
    done = [x.r for x in xs if x.r is not None]
    if not done:
        return f"открыто {sum(x.exit_ts is None for x in xs)}, закрытых нет"
    return (f"открыто {sum(x.exit_ts is None for x in xs)}, закрыто {len(done)}, средний {sum(done) / len(done):+.2f}R, "
            f"сумма {sum(done):+.2f}R")


def status_text(cfg: ReboundConfig) -> str:
    state = load_state(cfg)
    live = sum(s.end is None for s in state.sessions.values())
    flat = f" (без размера по глубине ${state.balance_flat:,.2f})" if cfg.depth_cuts is not None else ""
    return (f"  баланс ${state.balance:,.2f}{flat} (старт ${cfg.start_balance:,.0f}) | сессий учителя идёт {live}, "
            f"событий за 24 ч {cluster(state, max([e[1] for e in state.events], default=0))}\n"
            f"  реальные (N{cfg.cluster_n}): {summary([x for x in state.trades if x.real])}\n"
            f"  тени (все события): {summary(state.trades)}")
