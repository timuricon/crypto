"""
Прострел при сильно отрицательном фандинге → лонговый DCA-бот после отката — PUMP_FUNDING (раунд 181e; DRY-тень по
решению владельца 27.11). Деньги не участвуют; итог — в % депозита виртуального бота на событие; оценка — вперёд.

Каждый час (после закрытия часа), все USDT-перпы Bybit:
  1. Кандидаты — по тикерам: цена ≥ 1.4 × минимум 24 ч (без стейблов, без монет с открытым событием или на паузе).
     Прострел P — первый закрытый час за последние 48 ч, где close ≥ 1.5 × минимум low 24 прошлых часов; монета на
     Bybit ≥ 14 дней и медиана дневного оборота 30 дней до дня P ≥ $1 млн; пауза по монете 7 дней. База — минимум low
     24 ч до P.
  2. Фандинг: расчёты от P − 8 ч до P + 24 ч; первый ≤ −0.9% (ставка одного расчёта при любом интервале) — сигнал
     (не раньше P + 1 ч). Нет до P + 24 ч — событие закрыто без бота.
  3. Вход RC: от сигнала ≤ 72 ч — close ≤ максимум high от P × 0.8; затем ≤ 72 ч — close ≥ минимум low после отката
     × 1.05; вход — open следующего часа. Пропуск: вход < база × 1.3 или вход > дневная EMA20 (по дням до дня входа) × 1.6.
  4. Бот: база по рынку, докупки лимитками −5…−30% (7 ордеров, объём × 1.5), номинал всех ордеров = депозит × 3, тейк
     +5% от средней, после тейка новый цикл; внутри часа сначала low (докупки, ликвидация — весь депозит), тейк —
     по цене на начало часа и без докупок в этом часе; издержки: рынок 0.155%, лимитка 0.02%, фандинг — каждый расчёт.
     Выключение (закрытие часа): 7 дней или close ≤ база × 1.2 → без новых ордеров, тейк = средняя + 0.3%; по рынку —
     конец 30 дней. Бот пересчитывается каждый час заново по закрытым часам от входа (как pump_bot_181b.simulate —
     совпадение проверяется тестом scripts/test_breakout_pump.py).
Отличия от истории: событие ищется по живым часам (в истории — по дням-кандидатам), возраст и оборот — на день P.
Состояние — JSON-файл модуля (state_file).
"""
from __future__ import annotations

import json
import statistics as st
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from breakout.config import PumpConfig
from breakout.indicators import Bar
from breakout.universe import STABLE_OR_WRAPPED, Klines

HOUR, DAY = 3_600_000, 86_400_000
TAKER, MAKER, MMR = 0.00055 + 0.0010, 0.0002, 0.01      # как pump_bot_181b (рынок + проскальзывание 0.1%)
LOOKBACK_H, OLD_D = 48, 365


@dataclass
class Event:
    sym: str
    p_ts: int
    base: float
    rise: float
    old: bool
    stage: str = "funding"            # funding → entry → bot → done
    sig_ts: int | None = None
    fund_min: float | None = None
    hit_ts: int | None = None
    entry_ts: int | None = None
    entry: float | None = None
    dday: float | None = None
    reason: str | None = None
    pnl: float | None = None          # итог, доля депозита бота (у открытого — «если закрыть»)
    liq: bool = False
    cycles: int = 0
    fills: int = 0
    fund: float = 0.0
    hours: int = 0
    end_ts: int | None = None


@dataclass
class PumpState:
    events: list[Event] = field(default_factory=list)
    last_hour: int | None = None


@dataclass
class PumpDeps:
    tickers: Callable[[], list[tuple[str, float, float]]]       # (монета, цена, минимум 24 ч)
    hourly: Callable[[str], Klines]
    daily: Callable[[str], Klines]
    funding: Callable[[str, int, int], dict[int, float]]          # начало часа расчёта → ставка
    now_ms: Callable[[], int]


@dataclass
class PumpReport:
    lines: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class BotResult:
    finished: bool
    pnl: float
    liq: bool
    cycles: int
    fills: int
    fund: float
    hours: int
    why: str


# ───────────────────────── состояние ─────────────────────────

def load_state(cfg: PumpConfig) -> PumpState:
    file = Path(cfg.state_file)
    if not file.exists():
        return PumpState()
    raw = json.loads(file.read_text(encoding="utf-8"))
    return PumpState([Event(**e) for e in raw["events"]], raw.get("last_hour"))


def save_state(cfg: PumpConfig, state: PumpState) -> None:
    file = Path(cfg.state_file)
    tmp = file.with_suffix(".tmp")
    tmp.write_text(json.dumps(asdict(state), ensure_ascii=False), encoding="utf-8")
    tmp.replace(file)


# ───────────────────────── бот (как pump_bot_181b.simulate, выход T168) ─────────────────────────

def ladder(cfg: PumpConfig) -> tuple[list[float], list[float]]:
    """Уровни (доля цены старта цикла) и номиналы ордеров (доля депозита бота)."""
    n = round(cfg.depth / cfg.step)
    w = [cfg.mult ** k for k in range(n + 1)]
    return [1 - cfg.step * k for k in range(n + 1)], [cfg.leverage * x / sum(w) for x in w]


def run_bot(bars: list[Bar], fund: dict[int, float], base: float, cfg: PumpConfig) -> BotResult:
    """Бот с open первого бара по закрытым часам; не закончен — итог «если закрыть» по последнему close."""
    px, notional = ladder(cfg)
    n_orders, window = len(px), bars[:cfg.window_h]
    cash, qty, cost, fund_sum, fills = 1.0, 0.0, 0.0, 0.0, 0
    on, need_start, cycles = True, True, 0
    levels: list[float] = []
    nxt, take_px = n_orders, 0.0
    last = cfg.window_h - 1
    for i, b in enumerate(window):
        filled = False
        if on and need_start:
            levels = [b.o * x for x in px]
            qty, cost = notional[0] / b.o, notional[0]
            cash -= notional[0] * TAKER
            nxt, need_start, fills = 1, False, fills + 1
            take_px = b.o * (1 + cfg.take)
        rate = fund.get(b.t) if i > 0 else None
        if rate is not None and qty > 0:
            cash -= rate * qty * b.o
            fund_sum -= rate * qty * b.o
        while nxt < n_orders and b.l <= levels[nxt]:
            qty += notional[nxt] / levels[nxt]
            cost += notional[nxt]
            cash -= notional[nxt] * MAKER
            nxt, filled, fills = nxt + 1, True, fills + 1
        if qty > 0 and cash + (qty * b.l - cost) <= MMR * qty * b.l:
            return BotResult(True, -1.0, True, cycles, fills, fund_sum, i + 1, "ликвидация")
        if qty > 0 and not filled and b.h >= take_px:
            cash += (qty * take_px - cost) - qty * take_px * MAKER
            qty, cost, cycles = 0.0, 0.0, cycles + 1
            if not on or off_now(i, b.c, base, cfg):
                return BotResult(True, cash - 1, False, cycles, fills, fund_sum, i + 1, "тейк после выключения")
            need_start = True
            continue
        if filled:
            take_px = cost / qty * (1 + (cfg.take if on else cfg.min_take))
        if on and off_now(i, b.c, base, cfg):
            on, nxt = False, n_orders
            if qty == 0:
                return BotResult(True, cash - 1, False, cycles, fills, fund_sum, i + 1, "выключен без позиции")
            take_px = cost / qty * (1 + cfg.min_take)
        if i == last and qty > 0:
            cash += (qty * b.c - cost) - qty * b.c * TAKER
            return BotResult(True, cash - 1, False, cycles, fills, fund_sum, i + 1, "конец 30 дней")
    if len(window) == cfg.window_h:
        return BotResult(True, cash - 1, False, cycles, fills, fund_sum, len(window), "конец 30 дней")
    mtm = cash + (qty * window[-1].c - cost if window else 0.0) - 1
    return BotResult(False, mtm, False, cycles, fills, fund_sum, len(window), "идёт" if on else "выключен, ждёт тейк")


def off_now(i: int, close: float, base: float, cfg: PumpConfig) -> bool:
    return (i + 1) >= cfg.hours or close <= base * cfg.base_off


# ───────────────────────── поиск события ─────────────────────────

def find_pump(bars: list[Bar], cfg: PumpConfig, since: int, not_before: int) -> int | None:
    """Индекс первого часа прострела с t ≥ since и ≥ not_before (пауза); None — нет."""
    for i in range(24, len(bars)):
        if bars[i].t < max(since, not_before) or bars[i].t - bars[i - 24].t != 24 * HOUR:
            continue
        base = min(b.l for b in bars[i - 24:i])
        if base > 0 and bars[i].c >= cfg.rise * base:
            return i
    return None


def eligible(daily: Klines, p_ts: int, cfg: PumpConfig) -> tuple[bool, int]:
    """Возраст (дней до дня P) ≥ 14 и медиана оборота 30 дней до дня P ≥ $1 млн → (да / нет, возраст)."""
    day0 = p_ts // DAY * DAY
    k = sum(1 for b in daily.closed if b.t < day0)
    if k < cfg.min_age_d:
        return False, k
    return st.median(daily.turnover[max(0, k - 30):k]) >= cfg.min_turnover, k


def ema_seeded(values: list[float], period: int) -> float:
    """EMA со стартом от первого значения (как export_181.ema в исследовании)."""
    a, v = 2 / (period + 1), values[0]
    for x in values[1:]:
        v += a * (x - v)
    return v


def rc_entry(bars: list[Bar], p: int, sig: int, cfg: PumpConfig) -> tuple[str, int | None, int | None]:
    """Вход RC по часам от прострела: ("ждём" / "вход" / "нет", индекс отката, индекс часа входа). Индекс входа может
    указывать на формирующийся час (bars[-1] — формирующийся, если он передан)."""
    peak = max(b.h for b in bars[p:sig]) if sig > p else bars[p].h
    hit = None
    for i in range(sig, min(len(bars) - 1, sig + cfg.wait_h)):
        peak = max(peak, bars[i].h)
        if bars[i].c <= peak * (1 - cfg.drop):
            hit = i
            break
    if hit is None:
        return ("ждём" if len(bars) - 1 < sig + cfg.wait_h else "нет"), None, None
    low = bars[hit].l
    for i in range(hit + 1, min(len(bars) - 1, hit + cfg.confirm_h)):
        if bars[i].c >= low * cfg.confirm_up:
            return "вход", hit, i + 1
        low = min(low, bars[i].l)
    return ("ждём" if len(bars) - 1 < hit + cfg.confirm_h else "нет"), hit, None


# ───────────────────────── цикл ─────────────────────────

def run_cycle(cfg: PumpConfig, deps: PumpDeps) -> PumpReport:
    rep = PumpReport()
    state = load_state(cfg)
    now = deps.now_ms()
    detect(cfg, state, deps, now, rep)
    for ev in [e for e in state.events if e.stage != "done"]:
        try:
            advance(cfg, ev, deps, now, rep)
        except Exception as e:                       # сеть / данные — событие ждёт следующего часа
            rep.errors.append(f"{ev.sym}: {str(e)[:120]}")
    state.last_hour = now // HOUR * HOUR
    save_state(cfg, state)
    return rep


def detect(cfg: PumpConfig, state: PumpState, deps: PumpDeps, now: int, rep: PumpReport) -> None:
    busy = {e.sym for e in state.events if e.stage != "done"}
    last_p: dict[str, int] = {}
    for e in state.events:
        last_p[e.sym] = max(last_p.get(e.sym, 0), e.p_ts)
    try:
        tick = deps.tickers()
    except Exception as e:
        rep.errors.append(f"тикеры: {e}")
        return
    for sym, price, low24 in tick:
        if sym in STABLE_OR_WRAPPED or sym in busy or low24 <= 0 or price < cfg.prefilter * low24:
            continue
        try:
            new_event(cfg, state, deps, sym, now, last_p.get(sym, 0), rep)
        except Exception as e:
            rep.errors.append(f"{sym}: {str(e)[:120]}")


def new_event(cfg: PumpConfig, state: PumpState, deps: PumpDeps, sym: str, now: int, last_p: int,
              rep: PumpReport) -> None:
    bars = deps.hourly(sym).closed
    p = find_pump(bars, cfg, now - LOOKBACK_H * HOUR, last_p + cfg.pause_d * DAY if last_p else 0)
    if p is None:
        return
    ok, age = eligible(deps.daily(sym), bars[p].t, cfg)
    if not ok:
        return
    base = min(b.l for b in bars[p - 24:p])
    state.events.append(Event(sym, bars[p].t, base, bars[p].c / base, age >= OLD_D))


def advance(cfg: PumpConfig, ev: Event, deps: PumpDeps, now: int, rep: PumpReport) -> None:
    if ev.stage == "funding":
        wait_funding(cfg, ev, deps, now, rep)
    if ev.stage == "entry":
        wait_entry(cfg, ev, deps, rep)
    if ev.stage == "bot":
        step_bot(cfg, ev, deps, now, rep)


def wait_funding(cfg: PumpConfig, ev: Event, deps: PumpDeps, now: int, rep: PumpReport) -> None:
    a, z = ev.p_ts - cfg.fund_from_h * HOUR, ev.p_ts + cfg.fund_to_h * HOUR
    fund = {t: r for t, r in deps.funding(ev.sym, a - 1, min(now, z + HOUR)).items() if a <= t <= z}
    ev.fund_min = min(fund.values(), default=None)
    hit = min((t for t, r in fund.items() if r <= cfg.fund_max), default=None)
    if hit is not None:
        ev.sig_ts, ev.stage = max(hit, ev.p_ts + HOUR), "entry"
        rep.lines.append(f"⚡ {ev.sym}: прострел ×{ev.rise:.2f} за сутки ({_ts(ev.p_ts)}), фандинг {100 * fund[hit]:+.2f}% → "
                         f"жду откат 20% от максимума и подтверждение +5% (до 72 + 72 ч)"
                         + (" · старичок" if ev.old else " · молодая"))
    elif now >= z + HOUR:
        ev.stage, ev.reason = "done", "фандинг не ниже −0.9%"


def wait_entry(cfg: PumpConfig, ev: Event, deps: PumpDeps, rep: PumpReport) -> None:
    k = deps.hourly(ev.sym)
    bars = [*k.closed, *([k.forming] if k.forming else [])]
    idx = {b.t: i for i, b in enumerate(bars)}
    p, sig = idx.get(ev.p_ts), idx.get(ev.sig_ts)
    if p is None or sig is None:
        if sig is None and ev.sig_ts > bars[-1].t:
            return
        ev.stage, ev.reason = "done", "нет часовых свечей прострела"
        return
    status, hit, j = rc_entry(bars, p, sig, cfg)
    if status == "ждём":
        return
    if status == "нет":
        ev.stage, ev.reason = "done", "нет отката 20%" if hit is None else "нет подтверждения после отката"
        return
    ev.hit_ts, ev.entry_ts, ev.entry = bars[hit].t, bars[j].t, bars[j].o
    if ev.entry < ev.base * cfg.min_entry_x:
        ev.stage, ev.reason = "done", f"вход у прострела (×{ev.entry / ev.base:.2f} к базе < ×{cfg.min_entry_x})"
        return
    closes = [b.c for b in deps.daily(ev.sym).closed if b.t < ev.entry_ts // DAY * DAY]
    ev.dday = ev.entry / ema_seeded(closes, 20) - 1 if closes else None
    if ev.dday is not None and ev.dday > cfg.day_cap - 1:
        ev.stage, ev.reason = "done", f"D16: вход выше дневной EMA20 на {100 * ev.dday:.0f}%"
        rep.lines.append(f"⏭ {ev.sym}: откат и подтверждение есть, но вход выше дневной EMA20 на {100 * ev.dday:.0f}% "
                         f"(> {100 * (cfg.day_cap - 1):.0f}%) — бот не запускается")
        return
    ev.stage = "bot"
    rep.lines.append(f"🟢 {ev.sym}: виртуальный бот с {_ts(ev.entry_ts)} по {ev.entry:.6g} | ×{ev.entry / ev.base:.2f} к точке "
                     f"прострела, до дневной EMA20 {'—' if ev.dday is None else f'{100 * ev.dday:+.0f}%'} | плечо "
                     f"{cfg.leverage}, докупки до −{100 * cfg.depth:.0f}%, тейк {100 * cfg.take:.0f}%")


def step_bot(cfg: PumpConfig, ev: Event, deps: PumpDeps, now: int, rep: PumpReport) -> None:
    bars = [b for b in deps.hourly(ev.sym).closed if b.t >= ev.entry_ts]
    if not bars:
        return
    fund = deps.funding(ev.sym, ev.entry_ts - 1, now)
    r = run_bot(bars, fund, ev.base, cfg)
    ev.pnl, ev.liq, ev.cycles, ev.fills, ev.fund, ev.hours = r.pnl, r.liq, r.cycles, r.fills, r.fund, r.hours
    if r.finished:
        ev.stage, ev.reason, ev.end_ts = "done", r.why, ev.entry_ts + r.hours * HOUR
        rep.lines.append(f"{'✅' if r.pnl > 0 else '❌'} {ev.sym}: бот закончен ({r.why}) за {r.hours} ч | итог "
                         f"{100 * r.pnl:+.1f}% депозита бота | тейков {r.cycles}, фандинг {100 * r.fund:+.2f}%")
    else:
        ev.reason = r.why


# ───────────────────────── отчёт ─────────────────────────

def _ts(t: int) -> str:
    return datetime.fromtimestamp(t / 1000, tz=timezone.utc).strftime("%d.%m %H:00")


def bots_done(state: PumpState) -> list[Event]:
    return [e for e in state.events if e.stage == "done" and e.entry_ts is not None and e.pnl is not None
            and e.end_ts is not None]


def status_text(cfg: PumpConfig) -> str:
    state = load_state(cfg)
    act = {s: [e for e in state.events if e.stage == s] for s in ("funding", "entry", "bot")}
    done = bots_done(state)
    lines = [f"  ждут фандинг {len(act['funding'])}, ждут откат / подтверждение {len(act['entry'])}, ботов идёт "
             f"{len(act['bot'])}"]
    for e in act["bot"]:
        lines.append(f"    {e.sym}: {e.hours} ч, {e.reason}, «если закрыть» {100 * (e.pnl or 0):+.1f}%, тейков {e.cycles}")
    if done:
        p = [e.pnl for e in done]
        lines.append(f"  закончено ботов {len(p)}: средняя {100 * st.mean(p):+.1f}%, медиана {100 * st.median(p):+.1f}%, "
                     f"ликвидаций {sum(e.liq for e in done)}, в плюсе {sum(x > 0 for x in p)} "
                     f"(история 181e: проверка +14.9%, ликв. 2%)")
    else:
        lines.append("  закончено ботов: нет")
    skipped: dict[str, int] = {}
    for e in state.events:
        if e.stage == "done" and e.entry_ts is None or (e.reason or "").startswith(("D16", "вход у")):
            key = (e.reason or "").split(":")[0].split(" (")[0]
            skipped[key] = skipped.get(key, 0) + 1
    if skipped:
        lines.append("  событий без бота: " + "; ".join(f"{k} {v}" for k, v in sorted(skipped.items())))
    return "\n".join(lines)


def trades_text(cfg: PumpConfig, limit: int) -> str:
    done = bots_done(load_state(cfg))[-limit:]
    rows = [f"  {'✅' if e.pnl > 0 else '❌'} {e.sym} {_ts(e.entry_ts)} → {e.reason} {100 * e.pnl:+.1f}% депозита бота, "
            f"тейков {e.cycles}" for e in done]
    return f"<b>{cfg.name}</b> — законченные боты:\n" + ("\n".join(rows) or "  нет")


# ───────────────────────── живые данные ─────────────────────────

def live_tickers() -> list[tuple[str, float, float]]:
    from breakout.data import bybit_public
    data = bybit_public("/v5/market/tickers", {"category": "linear"}, "тикеры")
    out = []
    for x in data["result"]["list"]:
        s = x.get("symbol", "")
        if s.endswith("USDT") and "-" not in s and x.get("lowPrice24h") and x.get("lastPrice"):
            out.append((s[:-4], float(x["lastPrice"]), float(x["lowPrice24h"])))
    return out
