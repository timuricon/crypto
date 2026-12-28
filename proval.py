"""
Лонг «провал» на крупных монетах — BREAKOUT_PROVAL_LONG (раунды 248b / 250, 254–258; DRY по решению владельца 03.12).
Деньги не участвуют. Выводы — только для крупных монет (проверено на 28), на весь рынок не переносится.

Монеты — ProvalConfig.coins (28 монет раундов 254–258). Сигнал — на закрытии дня D (правило 248b, r254.auto_signals):
  close < EMA200, EMA20 < EMA50, close ниже EMA20 на ≥ 6%, RSI(27) ≤ 42, за 30 дней close −5% и глубже, нижняя тень
  ≥ 35% свечи, low дня ≤ −10% к закрытию накануне; после сигнала монета молчит 5 дней (EMA и RSI — с затравкой первым
  значением, как в исследовании).
Вход — по open 00:00 UTC дня D+1. Стоп −12% от входа. После +10% (по high часа) стоп со следующего часа — вход +0.2%
  (безубыток с комиссией). Тейк +20% от входа (лимит, не в баре стопа). Не дольше 30 дней — по close последнего часа.
  Внутри часа — сначала стоп (гэп — по open), потом тейк. Комиссии: вход и стоп / время — тейкер 0.055%, тейк — мейкер
  0.02%; фандинг по факту. Итог — в R (риск = 12% от входа) и $ (R × 0.6% баланса на старте). Сделки одной монеты могут
  идти одновременно (как в исследовании: сигналы через ≥ 6 дней, удержание до 30).
Пересчёт сделки — заново от старта по закрытым часовым свечам каждый час; состояние — JSON-файл модуля.
Паритет с исследованием (r254.auto_signals, r255.simulate) — scripts/test_breakout_proval.py.
"""
from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from breakout.config import ProvalConfig
from breakout.indicators import Bar
from breakout.universe import Klines

HOUR, DAY = 3_600_000, 86_400_000


@dataclass
class ProvalDeps:
    hourly: Callable[[str], Klines]
    daily: Callable[[str], Klines]
    funding: Callable[[str, int, int], dict[int, float]]
    now_ms: Callable[[], int]


@dataclass
class ProvalTrade:
    sym: str
    signal_day: str
    start: int                         # open 00:00 UTC дня D+1, мс
    risk_usd: float                    # 1R = risk × баланс на старте
    entry: float | None = None
    end: int | None = None
    reason: str | None = None          # стоп / безубыток / тейк / время
    r: float | None = None
    mark: float = 0.0                  # «если закрыть сейчас», R


@dataclass
class ProvalState:
    balance: float
    trades: list[ProvalTrade] = field(default_factory=list)
    last_day: str | None = None


@dataclass
class ProvalReport:
    lines: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


def load_state(cfg: ProvalConfig) -> ProvalState:
    file = Path(cfg.state_file)
    if not file.exists():
        return ProvalState(cfg.start_balance)
    raw = json.loads(file.read_text(encoding="utf-8"))
    raw["trades"] = [ProvalTrade(**x) for x in raw["trades"]]
    return ProvalState(**raw)


def save_state(cfg: ProvalConfig, state: ProvalState) -> None:
    file = Path(cfg.state_file)
    tmp = file.with_suffix(".tmp")
    tmp.write_text(json.dumps(asdict(state), ensure_ascii=False), encoding="utf-8")
    tmp.replace(file)


# ───────────────────────── сигнал 248b ─────────────────────────

def ema_seed(x: list[float], n: int) -> list[float]:
    """EMA с затравкой первым значением (r254.ema)."""
    a, out = 2 / (n + 1), []
    for v in x:
        out.append(v if not out else a * v + (1 - a) * out[-1])
    return out


def signals(bars: list[Bar]) -> list[int]:
    """Индексы дней-сигналов правила 248b по закрытым дневкам (= r254.auto_signals)."""
    o, h, l, c = ([getattr(b, k) for b in bars] for k in "ohlc")
    e20, e50, e200 = ema_seed(c, 20), ema_seed(c, 50), ema_seed(c, 200)
    df = [0.0] + [c[i] - c[i - 1] for i in range(1, len(c))]
    up, dn = ema_seed([max(x, 0.0) for x in df], 27), ema_seed([max(-x, 0.0) for x in df], 27)
    out, last = [], -99
    for i in range(30, len(c) - 1):
        rsi = 100 - 100 / (1 + up[i] / max(dn[i], 1e-12))
        rng = h[i] - l[i]
        wick = (min(o[i], c[i]) - l[i]) / rng if rng > 0 else 0.0
        ok = (c[i] < e200[i] and e20[i] < e50[i] and c[i] / e20[i] - 1 <= -0.06 and rsi <= 42
              and c[i] / c[i - 30] - 1 <= -0.05 and wick >= 0.35 and l[i] / c[i - 1] - 1 <= -0.10)
        if i - last <= 5 or not ok:
            continue
        last = i
        out.append(i)
    return out


def signal_on(d1: Klines, day: str) -> bool:
    """Сигнал на закрытом дне day. Как в исследовании, последний бар ряда не проверяется — к закрытым дневкам
    добавляется формирующийся (или заглушка), чтобы день day был не последним."""
    bars = list(d1.closed)
    if not bars or bars[-1].day != day:
        return False
    tail = d1.forming or Bar(bars[-1].t + DAY, "next", bars[-1].c, bars[-1].c, bars[-1].c, bars[-1].c)
    return len(bars) - 1 in signals(bars + [tail])


# ───────────────────────── исполнение (r255.simulate: рынок, стоп −12%, BE+T20) ─────────────────────────

@dataclass
class Replay:
    reason: str | None
    end: int
    r: float
    entry: float


def replay(bars: list[Bar], funding: dict[int, float], cfg: ProvalConfig) -> Replay | None:
    """Сделка с open bars[0]; bars — закрытые часы подряд. None — нет баров."""
    if not bars:
        return None
    px = bars[0].o
    stop, peak, armed, fund = px * (1 - cfg.stop), px, False, 0.0
    end_t = bars[0].t + cfg.hold_days * DAY

    def frac(exit_px: float, fee: float) -> float:
        return exit_px / px - 1 - cfg.fee_taker - exit_px / px * fee - fund

    for b in bars:
        fund += funding.get(b.t, 0.0) * b.o / px
        if b.l <= stop:
            why = "стоп" if not armed else "безубыток"
            return Replay(why, b.t + HOUR, frac(min(stop, b.o), cfg.fee_taker) / cfg.stop, px)
        if b.h >= px * (1 + cfg.take):
            return Replay("тейк", b.t + HOUR, frac(max(px * (1 + cfg.take), b.o), cfg.fee_maker) / cfg.stop, px)
        peak = max(peak, b.h)
        if peak >= px * (1 + cfg.be_trigger):
            armed = True
            stop = max(stop, px * (1 + cfg.be_offset))
        if b.t + HOUR >= end_t:
            return Replay("время", b.t + HOUR, frac(b.c, cfg.fee_taker) / cfg.stop, px)
    last = bars[-1]
    return Replay(None, last.t + HOUR, frac(last.c, cfg.fee_taker) / cfg.stop, px)


# ───────────────────────── цикл ─────────────────────────

def step_trades(cfg: ProvalConfig, state: ProvalState, deps: ProvalDeps, rep: ProvalReport) -> None:
    now = deps.now_ms()
    for x in state.trades:
        if x.end is not None or now < x.start + HOUR:
            continue
        try:
            bars = [b for b in deps.hourly(x.sym).closed if b.t >= x.start]
            fund = deps.funding(x.sym, x.start - 1, now) if bars else {}
        except Exception as e:                       # сеть / Bybit — пересчёт в следующий час
            rep.errors.append(f"{x.sym}: {e}")
            continue
        if not bars or bars[0].t != x.start:
            continue
        res = replay(bars, fund, cfg)
        if res is None:
            continue
        if x.entry is None:
            rep.lines.append(f"🟢 провал {x.sym}: вход {res.entry:.6g} (open {datetime.fromtimestamp(x.start / 1000, tz=timezone.utc):%d.%m} "
                             f"00:00 UTC) | стоп {res.entry * (1 - cfg.stop):.6g} | тейк {res.entry * (1 + cfg.take):.6g}")
        x.entry, x.mark = res.entry, res.r
        if res.reason is not None:
            x.end, x.reason, x.r = res.end, res.reason, res.r
            state.balance += x.risk_usd * res.r
            rep.lines.append(f"{'✅' if res.r > 0 else '❌'} провал {x.sym} закрыт ({res.reason}) | {res.r:+.2f}R "
                             f"${x.risk_usd * res.r:+.2f}")


def new_signals(cfg: ProvalConfig, state: ProvalState, deps: ProvalDeps, day: str, rep: ProvalReport) -> None:
    start = int(datetime.fromisoformat(day).replace(tzinfo=timezone.utc).timestamp() * 1000) + DAY
    for sym in cfg.coins:
        try:
            hit = signal_on(deps.daily(sym), day)
        except Exception as e:                       # нет дневок — без сигнала
            rep.errors.append(f"{sym}: {e}")
            continue
        if hit and not any(x.sym == sym and x.signal_day == day for x in state.trades):
            state.trades.append(ProvalTrade(sym, day, start, state.balance * cfg.risk))
            rep.lines.append(f"⚪ провал {sym}: сигнал {day} → вход по open {datetime.fromtimestamp(start / 1000, tz=timezone.utc):%d.%m} 00:00 UTC")


def run_cycle(cfg: ProvalConfig, deps: ProvalDeps) -> ProvalReport:
    """Раз в час: пересчёт сделок; один раз за день — сигналы закрытого вчера дня (вход — open сегодня 00:00 UTC)."""
    rep = ProvalReport()
    state = load_state(cfg)
    day = datetime.fromtimestamp(deps.now_ms() / 1000 - 86_400, tz=timezone.utc).date().isoformat()
    if state.last_day != day:
        new_signals(cfg, state, deps, day, rep)
        state.last_day = day
    step_trades(cfg, state, deps, rep)
    save_state(cfg, state)
    return rep


def status_text(cfg: ProvalConfig) -> str:
    state = load_state(cfg)
    live = [x for x in state.trades if x.end is None]
    done = [x.r for x in state.trades if x.r is not None]
    lines = [f"  баланс ${state.balance:,.2f} (старт ${cfg.start_balance:,.0f}) | открыто {len(live)} | закрыто {len(done)}"
             + (f", средний {sum(done) / len(done):+.2f}R, сумма {sum(done):+.2f}R" if done else "")]
    lines += [f"  🟢 {x.sym} с {datetime.fromtimestamp(x.start / 1000, tz=timezone.utc):%d.%m} | вход "
              f"{x.entry if x.entry is not None else '—'} | сейчас {x.mark:+.2f}R" for x in live]
    return "\n".join(lines)


def trades_text(cfg: ProvalConfig, limit: int) -> str:
    done = [x for x in load_state(cfg).trades if x.r is not None][-limit:]
    rows = [f"  {'✅' if x.r > 0 else '❌'} {x.sym} {x.signal_day} → {x.reason} {x.r:+.2f}R ${x.r * x.risk_usd:+.2f}"
            for x in done]
    return f"<b>{cfg.name}</b> — закрытые сделки:\n" + ("\n".join(rows) or "  нет")
