"""
Лонг-сетка K+ с фильтром R1 — BREAKOUT_LONG_GRID_KPLUS (раунды 217 R1 → B, 261, 262; DRY по решению владельца 03.12).
Деньги не участвуют (REAL для лонг-сеток в боте нет). Белые пятна 257: в плюсе почти во всех режимах BTC, в т. ч. ОТКАТ.

Монеты — места 1–top_rank на день (без BTC): по медиане оборота 30 дней (cfg.universe "turn", с 26.12; так считались все
раунды сетки) или по капитализации CoinMarketCap ("cap", как было с 03.12); фильтр панели 36 (liquid_enough).
Старт сессии — на каждом часе, если монета свободна, живых сессий < max_sessions и выполнен R1 по закрытым барам:
  ATRд (ATR14 — простое среднее TR — последнего закрытого дня / его close) в [atr_min; 30%] и последняя закрытая 4H
  в «падении» (EMA50 < EMA200 и close < EMA50; EMA с затравкой первым значением, как grid_216.ema).
Сетка K+ (grid_217, тип «take»): сделка — 6 частей с весами 1.6^i, докупки через 0.5 ATRд от цены старта сделки, тейк
  take ATRд сессии от средней (не в баре старта сделки и не в баре докупки), стоп сделки min(4 ATRд, 60%) от её старта (гэп —
  по open); после тейка новая сделка с open следующего часа; стоп закрывает сессию; сессия — до 168 часов, остаток —
  по close последнего часа. Размер: худший случай сделки = 1% баланса на старте сессии (1R), объём ≤ 15%; комиссия
  0.1% на сторону. Итог сессии — в R и $ (R × 1% баланса на старте).
Сессия пересчитывается заново от старта по закрытым часовым свечам каждый час; итог закрытой — в баланс.
Состояние — JSON-файл модуля (state_file). Паритет движка с scripts/grid_217.py — scripts/test_breakout_longgrid.py.
"""
from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path

from breakout.config import LongGridConfig
from breakout.indicators import Bar, atr_sma
from breakout.universe import CapUniverse, Klines, TurnUniverse, liquid_enough

HOUR, H4, DAY = 3_600_000, 14_400_000, 86_400_000


# ───────────────────────── данные и состояние ─────────────────────────

@dataclass
class LongGridDeps:
    hourly: Callable[[str], Klines]
    h4: Callable[[str], Klines]
    daily: Callable[[str], Klines]
    cap: CapUniverse | TurnUniverse    # места монет на день
    now_ms: Callable[[], int]


@dataclass
class BarCache:
    """Свечи монеты до закрытия следующего бара: дневки и 4H не перекачиваются каждый час (≈ 100 монет)."""
    fetch: Callable[[str], Klines]
    bar_ms: int
    now_ms: Callable[[], int]
    store: dict[str, Klines] = field(default_factory=dict)

    def __call__(self, sym: str) -> Klines:
        k = self.store.get(sym)
        if k is not None and k.closed and self.now_ms() < k.closed[-1].t + 2 * self.bar_ms:
            return k
        k = self.fetch(sym)
        self.store[sym] = k
        return k


@dataclass
class LGSession:
    sym: str
    start: int                         # open часа старта, мс UTC
    atr: float                         # ATRд на старте (доля цены)
    risk_usd: float                    # 1R = 1% баланса на старте
    end: int | None = None
    reason: str | None = None          # тейки + стоп / время
    r: float | None = None             # итог закрытой сессии, R
    mark: float = 0.0                  # «если закрыть сейчас», R
    deals: int = 0
    takes: int = 0
    maxfills: int = 0
    take: float = 0.5                  # тейк, ATRд от средней; у сессий до patch_kptake — 0.5
    low: float = 0.10                  # граница ATRд, по которой сессия начата


@dataclass
class LongGridState:
    balance: float
    sessions: list[LGSession] = field(default_factory=list)
    last_hour: int | None = None       # последний час, для которого проверены старты


@dataclass
class LongGridReport:
    lines: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


def load_state(cfg: LongGridConfig) -> LongGridState:
    file = Path(cfg.state_file)
    if not file.exists():
        return LongGridState(cfg.start_balance)
    raw = json.loads(file.read_text(encoding="utf-8"))
    raw["sessions"] = [LGSession(**x) for x in raw["sessions"]]
    return LongGridState(**raw)


def save_state(cfg: LongGridConfig, state: LongGridState) -> None:
    file = Path(cfg.state_file)
    tmp = file.with_suffix(".tmp")
    tmp.write_text(json.dumps(asdict(state), ensure_ascii=False), encoding="utf-8")
    tmp.replace(file)


def session_cfg(cfg: LongGridConfig, s: LGSession) -> LongGridConfig:
    """Настройки, с которыми сессия начата: тейк и граница ATRд — её собственные (patch_kptake)."""
    return replace(cfg, take_atr=s.take, atr_min=s.low)


# ───────────────────────── движок K+ (grid_217.run_session, режим take) ─────────────────────────

@dataclass
class Deal:
    j: int
    stop: float
    levels: list[float]
    weights: list[float]
    k: float
    fills: list[tuple[float, float]]

    def avg(self) -> float:
        return sum(w * x for w, x in self.fills) / sum(w for w, _ in self.fills)

    def pnl_r(self, px: float, fee: float) -> float:
        return self.k * sum(w * ((px - x) / x - 2 * fee) for w, x in self.fills)


def new_deal(base: float, a: float, cfg: LongGridConfig, j: int) -> Deal:
    raw = [cfg.mult ** i for i in range(cfg.parts)]
    w = [x / sum(raw) for x in raw]
    stop = base * (1 - min(cfg.stop_atr * a, cfg.stop_cap))
    levels = [base * (1 - cfg.step_atr * a * i) for i in range(cfg.parts)]
    worst = sum(wi * ((x - stop) / x + 2 * cfg.fee) for wi, x in zip(w, levels) if x > stop)
    return Deal(j, stop, levels, w, min(cfg.risk / worst, cfg.max_notional) / cfg.risk, [(w[0], base)])


@dataclass
class Replay:
    reason: str | None                 # None — сессия идёт
    j_end: int
    r: float                           # закрытые сделки + открытая по close последнего бара
    deals: int
    takes: int
    maxfills: int


def replay(bars: list[Bar], a: float, cfg: LongGridConfig) -> Replay:
    """Сессия с open bars[0]; bars — закрытые часы подряд. Завершена, если стоп или прошло cfg.hours часов."""
    end = cfg.hours                                  # последний бар сессии — bars[hours] (как j0 + hours в 217)
    r, deal, deals, takes, maxfills = 0.0, None, 0, 0, 0
    for j, b in enumerate(bars[:end + 1]):
        if deal is None:
            deal = new_deal(b.o, a, cfg, j)
            deals += 1
        nf = len(deal.fills)
        for i in range(nf, cfg.parts):
            x = deal.levels[i]
            if x > deal.stop and b.l <= x:
                deal.fills.append((deal.weights[i], x))
        maxfills = max(maxfills, len(deal.fills))
        if b.l <= deal.stop:
            px = b.o if j > deal.j and b.o <= deal.stop else deal.stop
            return Replay("стоп", j, r + deal.pnl_r(px, cfg.fee), deals, takes, maxfills)
        if j > deal.j and len(deal.fills) == nf:
            tgt = deal.avg() * (1 + cfg.take_atr * a)
            if b.h >= tgt:
                r += deal.pnl_r(max(tgt, b.o), cfg.fee)
                takes += 1
                deal = None
    last = min(end, len(bars) - 1)
    open_r = deal.pnl_r(bars[last].c, cfg.fee) if deal is not None and bars else 0.0
    done = len(bars) > end
    return Replay("время" if done else None, last, r + open_r, deals, takes, maxfills)


# ───────────────────────── фильтр R1 ─────────────────────────

def ema_seed(values: list[float], n: int) -> list[float]:
    """EMA с затравкой первым значением (grid_216.ema), без пропусков."""
    k, out = 2 / (n + 1), []
    for v in values:
        out.append(v if not out else out[-1] + k * (v - out[-1]))
    return out


def trend4_down(h4: Klines, t: int) -> bool | None:
    """«Падение» по последней 4H, закрытой к моменту t (EMA50 < EMA200 и close < EMA50); None — мало истории."""
    bars = [b for b in h4.closed if b.t + H4 <= t]
    if len(bars) < 201:
        return None
    c = [b.c for b in bars]
    e50, e200 = ema_seed(c, 50)[-1], ema_seed(c, 200)[-1]
    return e50 < e200 and c[-1] < e50


def day_atr(d1: Klines, t: int) -> tuple[float | None, int | None]:
    """ATRд последнего дня, закрытого к моменту t → (доля цены, индекс дня)."""
    idx = [k for k, b in enumerate(d1.closed) if b.t + DAY <= t]
    if not idx or idx[-1] < 13:
        return None, None
    i = idx[-1]
    a = atr_sma(d1.closed[:i + 1], 14)[i]
    return (a / d1.closed[i].c if a else None), i


def r1_ok(cfg: LongGridConfig, d1: Klines, h4: Klines, t: int) -> float | None:
    """R1 на старте t → ATRд или None (фильтр панели 36 — по дневкам)."""
    a, i = day_atr(d1, t)
    if a is None or i is None or not liquid_enough(d1.turnover, i) or not cfg.atr_min <= a <= cfg.atr_max:
        return None
    return a if trend4_down(h4, t) else None


# ───────────────────────── цикл ─────────────────────────

def step_sessions(cfg: LongGridConfig, state: LongGridState, deps: LongGridDeps, rep: LongGridReport) -> None:
    for s in state.sessions:
        if s.end is not None:
            continue
        try:
            bars = [b for b in deps.hourly(s.sym).closed if b.t >= s.start]
        except Exception as e:                       # сеть / Bybit — пересчёт в следующий час
            rep.errors.append(f"{s.sym}: часовки не получены ({e})")
            continue
        if not bars or bars[0].t != s.start:
            continue
        x = replay(bars, s.atr, session_cfg(cfg, s))
        s.mark, s.deals, s.takes, s.maxfills = x.r, x.deals, x.takes, x.maxfills
        if x.reason is not None:
            s.end, s.reason, s.r = bars[x.j_end].t + HOUR, x.reason, x.r
            usd = s.risk_usd * x.r
            state.balance += usd
            rep.lines.append(f"{'✅' if x.r > 0 else '❌'} K+ {s.sym} закрыта ({x.reason}, тейков {x.takes}) | "
                             f"{x.r:+.2f}R ${usd:+.2f}")


def candidates(cfg: LongGridConfig, deps: LongGridDeps, day: str) -> list[str]:
    """Монеты дня по месту (меньше — раньше), без BTC."""
    top = deps.cap.top(day, cfg.top_rank)
    return [s for s, _ in sorted(top.items(), key=lambda x: x[1]) if s != "BTC"]


def start_sessions(cfg: LongGridConfig, state: LongGridState, deps: LongGridDeps, start: int, rep: LongGridReport) -> None:
    """Старт с open часа start: R1 по барам, закрытым до start; монета свободна; живых сессий < max_sessions."""
    day = datetime.fromtimestamp((start - DAY) / 1000, tz=timezone.utc).date().isoformat()
    busy = {s.sym for s in state.sessions if s.end is None or s.end > start}
    live = sum(s.end is None for s in state.sessions)
    for sym in candidates(cfg, deps, day):
        if live >= cfg.max_sessions:
            break
        if sym in busy:
            continue
        try:
            a = r1_ok(cfg, deps.daily(sym), deps.h4(sym), start)
        except Exception as e:                       # нет свечей — без старта
            rep.errors.append(f"{sym}: {e}")
            continue
        if a is None:
            continue
        risk = state.balance * cfg.risk
        state.sessions.append(LGSession(sym, start, a, risk, take=cfg.take_atr, low=cfg.atr_min))
        live += 1
        rep.lines.append(f"🟢 K+ {sym} старт {datetime.fromtimestamp(start / 1000, tz=timezone.utc):%d.%m %H}:00 UTC | "
                         f"ATRд {100 * a:.1f}% | шаг {100 * cfg.step_atr * a:.1f}%, тейк {100 * cfg.take_atr * a:.1f}% | 1R ${risk:.2f}")
    rep.errors.extend(deps.cap.warnings)
    deps.cap.warnings.clear()


def run_cycle(cfg: LongGridConfig, deps: LongGridDeps) -> LongGridReport:
    """Раз в час: пересчёт живых сессий, затем старты с open текущего часа (один раз на час)."""
    rep = LongGridReport()
    state = load_state(cfg)
    hour = deps.now_ms() // HOUR * HOUR
    step_sessions(cfg, state, deps, rep)
    if state.last_hour != hour:
        try:
            start_sessions(cfg, state, deps, hour, rep)
            state.last_hour = hour
        except RuntimeError as e:                    # список монет не собран: живые сессии сохранены, старты — в следующий час
            rep.errors.append(str(e)[:300])
    save_state(cfg, state)
    return rep


def status_text(cfg: LongGridConfig) -> str:
    state = load_state(cfg)
    live = [s for s in state.sessions if s.end is None]
    done = [s.r for s in state.sessions if s.r is not None]
    lines = [f"  баланс ${state.balance:,.2f} (старт ${cfg.start_balance:,.0f}) | сессий {len(live)}/{cfg.max_sessions} | "
             f"закрыто {len(done)}" + (f", средняя {sum(done) / len(done):+.3f}R, сумма {sum(done):+.2f}R" if done else "")]
    where = "обороту за 30 дней" if cfg.universe == "turn" else "капитализации"
    lines.append(f"  монеты: первые {cfg.top_rank} по {where}, ход за день от {100 * cfg.atr_min:.0f}%")
    lines += [f"  🟢 {s.sym} с {datetime.fromtimestamp(s.start / 1000, tz=timezone.utc):%d.%m %H}:00 | сейчас {s.mark:+.2f}R "
              f"| тейков {s.takes}, частей {s.maxfills}/{cfg.parts}" for s in live]
    return "\n".join(lines)


def trades_text(cfg: LongGridConfig, limit: int) -> str:
    done = [s for s in load_state(cfg).sessions if s.r is not None][-limit:]
    rows = [f"  {'✅' if s.r > 0 else '❌'} {s.sym} {datetime.fromtimestamp(s.start / 1000, tz=timezone.utc):%d.%m %H}:00 → "
            f"{s.reason}, тейков {s.takes} | {s.r:+.2f}R ${s.r * s.risk_usd:+.2f}" for s in done]
    return f"<b>{cfg.name}</b> — закрытые сессии:\n" + ("\n".join(rows) or "  нет")
