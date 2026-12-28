"""
Сетка от уровня на акциях — BREAKOUT_STOCK_LEVEL_GRID (раунды 304, 304b, 304c; DRY по решению владельца 09.12).
Деньги не участвуют (REAL для лонг-сеток в боте нет).

Бумаги — токены акций бота (stock_universe, как 304), дневки Yahoo (stock_candles). Раз в сутки после закрытия NYSE.
Сигнал (r296.signals, по закрытым дневкам): уровень — локальный максимум теней (±5 дней) за 120…10 дней до пробоя, не
пробитый закрытием до пробоя, после него откат: минимум теней ≤ уровень × 0.90; пробой — close дня b выше уровня, день
b−1 — не выше; закреп — ещё 2 close выше (день сигнала — третий); в день сигнала close > EMA26 и EMA9 > EMA26; из
нескольких уровней — самый высокий; между сигналами бумаги ≥ 30 торговых дней (считаются все сигналы, как в 296).
Фильтр 304: ATR(14, Уайлдер) дня сигнала > 4% от close.
Сессия (r304.grid_d, строгое исполнение 304b): база — уровень × 0.95; уровни — от open следующего торгового дня вниз
шагом 1.5% до базы (3…25; меньше 3 или open ≤ базы — «нет сетки»); первая часть — по рынку; каждая часть продаётся на
+1.5% от своего уровня (не в день покупки); сетка достраивается вверх за ценой, уровень, появившийся по максимуму дня,
покупается только со следующего дня; одновременно держится не больше исходного числа частей. Выход: close < база × 0.97
(стоп) / close первого дня после старта с EMA9 < EMA26 / 63 торговых дня. Комиссия 0.055% на сторону, проскальзывание
0.05% у рыночных; фандинга нет.
Размер: ячейка $1 000 из DRY-баланса $10 000, ≤ 10 сессий, без реинвеста; сигналы одного дня — в случайном порядке
(зерно — имя модуля и день), лишние пропускаются; одна сессия на бумагу. Ожидающая сессия (сигнал есть, следующего дня
ещё нет) занимает ячейку.
Правило владельца 09.12 (один аккаунт, one-way): на бумаге с живым REAL-шортом сетка не стартует; если REAL-шорт открылся
на бумаге с идущей сессией — выход по close торгового дня его открытия (причина «REAL-шорт»).
Сессия пересчитывается заново от старта по закрытым дневкам каждый прогон. Паритет с scripts/r304.py (grid_d, strict)
и scripts/r296.py (signals) — scripts/test_breakout_stockgrid.py.
Вторая колонка — исполнение на Bybit (09.12; токены — TradFi-перпы, торгуются 7 дней; 304d / 304e — на ценах Bybit
сетка хуже Yahoo на 0.5–1.4% за сессию, выборка мала): та же сессия ведётся вперёд по минутам перпа Bybit
(breakout/live_grid.py) с 09:30 Нью-Йорк дня старта; выход — в 16:00 Нью-Йорк дня, когда вышла сессия по Yahoo
(решение — по дневкам Yahoo, как в проверке; исполнение — по Bybit); фандинг — приближённо, fund_8h на занятую часть.
С 10.12 в колонке Bybit — ещё стоп ордером на бирже (форма BX раунда 304f; владелец: «зачем откладывать» — ночь и выходные
на Bybit): первая минута с минимумом ≤ база × 0.97 → выход по стопу (или по open минуты, если она открылась ниже);
итог Bybit на этом фиксируется, сессия по Yahoo идёт своим правилом. 304f: такой стоп форму не портит (+0.91% на сессию).
Итог модуля — по Yahoo (как проверено); Bybit — сравнение, копится до решения о REAL.
"""
from __future__ import annotations

import json
import random
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from breakout import live_grid
from breakout.config import StockGridConfig
from breakout.indicators import Bar, atr, ema

DAY = 86_400_000
NY = ZoneInfo("America/New_York")
SWING, LOOK_MAX, LOOK_MIN, PULL, HOLD, COOLDOWN = 5, 120, 10, 0.90, 2, 30
VOID = ("нет сетки",)


# ───────────────────────── данные и состояние ─────────────────────────

@dataclass
class StockGridDeps:
    bars: Callable[[str], list[Bar]]                        # тикер Yahoo → закрытые дневки
    universe: Callable[[], dict[str, str]]                  # токен → тикер Yahoo
    now_ms: Callable[[], int]
    real_shorts: Callable[[], dict[str, int]] = lambda: {}  # живые REAL-шорты: токен → время входа, мс (правило 09.12)
    minutes: Callable[[str, int, int], list[Bar]] | None = None   # минуты перпа Bybit (токен, с, по); None — без Bybit


@dataclass
class SGSession:
    sym: str
    yf: str
    signal_t: int                      # начало дневки сигнала, мс
    level: float
    base: float
    atr_pct: float
    slot_usd: float
    start: int | None = None           # начало дневки старта (следующий торговый день)
    end: int | None = None
    reason: str | None = None          # стоп / EMA / срок / REAL-шорт / нет сетки
    pnl: float | None = None           # итог закрытой, доля ячейки
    mark: float = 0.0                  # «если закрыть сейчас», доля ячейки
    levels: int = 0
    turns: int = 0
    bybit: dict | None = None          # живая сетка на минутах Bybit (live_grid.LiveGrid)
    bybit_pnl: float | None = None     # итог по Bybit, доля ячейки (с фандингом)
    bybit_mark: float = 0.0
    bybit_note: str | None = None      # нет перпа / нет сетки / нет минут — сравнения нет
    bybit_exit: str | None = None      # выход колонки Bybit раньше Yahoo: «биржевой стоп DD.MM HH:MM UTC» (304f BX)


@dataclass
class StockGridState:
    balance: float
    sessions: list[SGSession] = field(default_factory=list)


@dataclass
class StockGridReport:
    lines: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


def load_state(cfg: StockGridConfig) -> StockGridState:
    file = Path(cfg.state_file)
    if not file.exists():
        return StockGridState(cfg.start_balance)
    raw = json.loads(file.read_text(encoding="utf-8"))
    raw["sessions"] = [SGSession(**x) for x in raw["sessions"]]
    return StockGridState(**raw)


def save_state(cfg: StockGridConfig, state: StockGridState) -> None:
    file = Path(cfg.state_file)
    tmp = file.with_suffix(".tmp")
    tmp.write_text(json.dumps(asdict(state), ensure_ascii=False), encoding="utf-8")
    tmp.replace(file)


# ───────────────────────── сигнал (r296.signals) ─────────────────────────

def signals(d1: list[Bar]) -> list[tuple[int, float]]:
    """Все сигналы «пробой уровня + закреп» с паузой COOLDOWN торговых дней: (индекс дня сигнала, уровень)."""
    c, h = [b.c for b in d1], [b.h for b in d1]
    e9, e26 = ema(c, 9), ema(c, 26)
    sw = [k for k in range(SWING, len(h) - SWING) if h[k] == max(h[k - SWING:k + SWING + 1])]
    out: list[tuple[int, float]] = []
    last = -10 ** 9
    for i in range(LOOK_MAX + HOLD + 1, len(d1)):
        b = i - HOLD
        if i - last < COOLDOWN or e26[i] is None or e9[i] is None or not (c[i] > e26[i] and e9[i] > e26[i]):
            continue
        best = None
        for k in sw:
            if k < b - LOOK_MAX or k > b - LOOK_MIN:
                continue
            lv = h[k]
            if not (c[b] > lv >= c[b - 1] and all(c[j] > lv for j in range(b + 1, i + 1))):
                continue
            if max(c[k + 1:b]) >= lv or min(x.l for x in d1[k + 1:b]) > lv * PULL:
                continue
            best = lv if best is None else max(best, lv)
        if best is not None:
            out.append((i, best))
            last = i
    return out


def today_signal(d1: list[Bar], cfg: StockGridConfig) -> tuple[float, float] | None:
    """(уровень, ATR%), если последний закрытый день — сигнал с ATR% выше порога; иначе None."""
    sig = signals(d1)
    if not sig or sig[-1][0] != len(d1) - 1:
        return None
    a = atr(d1, cfg.atr_n)[-1]
    if a is None or a / d1[-1].c <= cfg.atr_min:
        return None
    return sig[-1][1], a / d1[-1].c


# ───────────────────────── движок (r304.grid_d, strict) ─────────────────────────

@dataclass
class Replay:
    reason: str | None                 # None — сессия идёт
    pnl: float                         # у идущей — с закрытием по close последнего дня
    turns: int
    levels: int
    days: int                          # торговых дней в сессии
    exit_index: int                    # индекс дня выхода / последнего дня


def levels_down(px0: float, base: float, cfg: StockGridConfig) -> list[float]:
    lv = [px0]
    while lv[-1] * (1 - cfg.step) >= base and len(lv) < cfg.max_lv:
        lv.append(lv[-1] * (1 - cfg.step))
    return lv


def dead_day(d1: list[Bar], k0: int, cfg: StockGridConfig) -> int | None:
    """Первый день после дня старта (в пределах срока) с EMA9 < EMA26."""
    c = [b.c for b in d1]
    e9, e26 = ema(c, 9), ema(c, 26)
    return next((j for j in range(k0 + 1, min(len(d1), k0 + cfg.cap + 1))
                 if e9[j] is not None and e26[j] is not None and e9[j] < e26[j]), None)


def replay(d1: list[Bar], k0: int, base: float, cfg: StockGridConfig, cut: int | None = None) -> Replay | None:
    """Сессия с open дня k0 по закрытые дни d1; cut — индекс дня вынужденного выхода. None — сетки нет."""
    px0 = d1[k0].o
    if px0 <= base:
        return None
    lv = levels_down(px0, base, cfg)
    if len(lv) < cfg.min_lv:
        return None
    n0, w = len(lv), 1 / len(lv)
    held: dict[int, float] = {0: px0 * (1 + cfg.slip)}
    pnl, turns, stop = -w * cfg.fee, 0, base * cfg.stop_x
    dead = dead_day(d1, k0, cfg)
    end = k0 + cfg.cap

    def close_all(px: float) -> float:
        out = px * (1 - cfg.slip)
        return sum(w * ((out - x) / x - cfg.fee) for x in held.values())

    last = min(end, len(d1) - 1) if cut is None else min(end, cut)
    for j in range(k0, last + 1):
        b = d1[j]
        sold = set()
        for k in sorted(held):
            if (j > k0 or k != 0) and b.h >= lv[k] * (1 + cfg.step):
                pnl += w * ((max(lv[k] * (1 + cfg.step), b.o) - held[k]) / held[k] - cfg.fee)
                del held[k]
                sold.add(k)
                turns += 1
        top, grown = max(lv), len(lv)
        while b.h >= top * (1 + cfg.step) * (1 + cfg.step):
            lv.append(top * (1 + cfg.step))
            top = lv[-1]
        for k, x in enumerate(lv[:grown]):                 # строго: новые уровни — со следующего дня
            if k not in held and k not in sold and len(held) < n0 and b.l <= x and (j > k0 or k != 0):
                held[k] = min(x, b.o) if b.o < x else x
                pnl -= w * cfg.fee
        if b.c < stop:
            return Replay("стоп", pnl + close_all(b.c), turns, len(lv), j - k0 + 1, j)
        if dead is not None and j >= dead:
            return Replay("EMA", pnl + close_all(b.c), turns, len(lv), j - k0 + 1, j)
    if last == end:
        return Replay("срок", pnl + close_all(d1[end].c), turns, len(lv), cfg.cap + 1, end)
    if cut is not None and last == cut:
        return Replay("REAL-шорт", pnl + close_all(d1[cut].c), turns, len(lv), cut - k0 + 1, cut)
    return Replay(None, pnl + close_all(d1[last].c), turns, len(lv), last - k0 + 1, last)


# ───────────────────────── цикл ─────────────────────────

def _day(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).date().isoformat()


def short_cut(d1: list[Bar], short_ts: int | None, k0: int) -> int | None | bool:
    """Индекс торгового дня открытия REAL-шорта (не раньше дня старта); False — такого закрытого дня ещё нет;
    None — шорта нет."""
    if short_ts is None:
        return None
    return next((j for j in range(k0, len(d1)) if d1[j].t + DAY > short_ts), False)


def ny_time(day_t: int, hour: int, minute: int = 0) -> int:
    """Мс UTC для hour:minute по Нью-Йорку в день day_t (полночь UTC дня)."""
    d = datetime.fromtimestamp(day_t / 1000, tz=timezone.utc).date()
    return int(datetime(d.year, d.month, d.day, hour, minute, tzinfo=NY).timestamp() * 1000)


def step_yahoo(cfg: StockGridConfig, state: StockGridState, s: SGSession, d1: list[Bar], shorts: dict[str, int],
               rep: StockGridReport) -> None:
    k0 = next((j for j, b in enumerate(d1) if b.t > s.signal_t), None)
    if k0 is None:
        return                                         # следующего дня ещё нет
    s.start = d1[k0].t
    cut = short_cut(d1, shorts.get(s.sym), k0)
    if cut is False:
        return                                         # REAL-шорт открыт, его день ещё не закрыт — ждём
    x = replay(d1, k0, s.base, cfg, cut)
    if x is None:
        s.end, s.reason, s.pnl = s.start, "нет сетки", 0.0
        return
    s.mark, s.levels, s.turns = x.pnl, x.levels, x.turns
    if x.reason is not None:
        s.end, s.reason, s.pnl = d1[x.exit_index].t, x.reason, x.pnl
        usd = s.slot_usd * x.pnl
        state.balance += usd
        rep.lines.append(f"{'✅' if x.pnl > 0 else '❌'} сетка {s.sym} закрыта ({x.reason}, дней {x.days}, продаж "
                         f"{x.turns}) | {100 * x.pnl:+.1f}% ячейки ${usd:+.2f}")


def bybit_pending(s: SGSession) -> bool:
    return s.start is not None and s.bybit_pnl is None and s.bybit_note is None and s.reason not in VOID


def _bybit_net(cfg: StockGridConfig, g: live_grid.LiveGrid, px: float) -> float:
    return live_grid.value(g, px, cfg.fee, cfg.slip) - live_grid.days(g) * 3 * cfg.fund_8h * live_grid.load(g)


def bybit_stop(cfg: StockGridConfig, s: SGSession, g: live_grid.LiveGrid, b: Bar, stop: float,
               rep: StockGridReport) -> None:
    """Стоп ордером на Bybit (304f BX): минута b дошла до стопа → всё закрыто по стопу или по open ниже него.
    Покупки этой минуты уже сделаны (пессимистично: цена сначала прошла уровни сетки, потом стоп)."""
    s.bybit = asdict(g)
    s.bybit_mark = s.bybit_pnl = _bybit_net(cfg, g, min(stop, b.o))
    s.bybit_exit = "биржевой стоп " + datetime.fromtimestamp(b.t / 1000, timezone.utc).strftime("%d.%m %H:%M UTC")
    rep.lines.append(f"   ↳ {s.sym} на Bybit: {s.bybit_exit}, {100 * s.bybit_pnl:+.1f}% (сессия по Yahoo идёт дальше)")


def step_bybit(cfg: StockGridConfig, s: SGSession, minutes: Callable[[str, int, int], list[Bar]], now: int,
               rep: StockGridReport) -> None:
    """Минуты перпа после последней обработанной, не дальше 16:00 Нью-Йорк дня выхода по Yahoo."""
    t_open = ny_time(s.start, 9, 30)
    exit_t = ny_time(s.end, 16) if s.end is not None else None
    g = live_grid.LiveGrid(**s.bybit) if s.bybit else None
    try:
        bars = minutes(s.sym, t_open if g is None else g.last_t + live_grid.MIN, min(now, exit_t or now))
    except RuntimeError as e:
        if "symbol" in str(e).lower():
            s.bybit_note = "нет перпа"
        else:
            rep.errors.append(f"{s.sym}: минуты Bybit не получены ({e})")
        return
    if g is None:
        if not bars:
            if exit_t is not None and now > exit_t:
                s.bybit_note = "нет минут"
            return
        if bars[0].t > t_open + 5 * live_grid.MIN:
            s.bybit_note = "нет минуты открытия"
            return
        g = live_grid.open_grid(bars[0].o, s.base, cfg.step, cfg.min_lv, cfg.max_lv, cfg.fee, cfg.slip, bars[0].t)
        if g is None:
            s.bybit_note = "нет сетки"
            return
    stop = s.base * cfg.stop_x
    for b in bars:
        live_grid.feed(g, b, cfg.step, cfg.fee)
        if b.l <= stop:
            bybit_stop(cfg, s, g, b, stop, rep)
            return
    s.bybit = asdict(g)
    if bars:
        s.bybit_mark = _bybit_net(cfg, g, bars[-1].c)
    if exit_t is not None and (g.last_t + live_grid.MIN >= exit_t or now > exit_t + DAY):
        s.bybit_pnl = s.bybit_mark
        rep.lines.append(f"   ↳ {s.sym} на Bybit: {100 * s.bybit_pnl:+.1f}% (Yahoo {100 * (s.pnl or 0):+.1f}%)")


def step_sessions(cfg: StockGridConfig, state: StockGridState, bars: dict[str, list[Bar]], shorts: dict[str, int],
                  rep: StockGridReport, minutes: Callable[[str, int, int], list[Bar]] | None = None,
                  now: int = 0) -> None:
    for s in state.sessions:
        if s.end is None and s.yf in bars:
            step_yahoo(cfg, state, s, bars[s.yf], shorts, rep)
        if minutes is not None and bybit_pending(s):
            step_bybit(cfg, s, minutes, now, rep)


def candidates(cfg: StockGridConfig, state: StockGridState, universe: dict[str, str], bars: dict[str, list[Bar]],
               shorts: dict[str, int]) -> list[SGSession]:
    """Сигналы последнего закрытого дня бумаг, свободных от сессии и REAL-шорта, в случайном порядке дня."""
    busy = {s.sym for s in state.sessions if s.end is None}
    seen = {(s.sym, s.signal_t) for s in state.sessions}
    out = []
    for sym, yf in sorted(universe.items()):
        d1 = bars.get(yf)
        if not d1 or sym in busy or sym in shorts or (sym, d1[-1].t) in seen:
            continue
        sig = today_signal(d1, cfg)
        if sig is not None:
            out.append(SGSession(sym, yf, d1[-1].t, sig[0], sig[0] * cfg.level_stop_x, sig[1], cfg.slot))
    day = max((s.signal_t for s in out), default=0)
    random.Random(f"{cfg.name}|{_day(day)}").shuffle(out)
    return out


def start_sessions(cfg: StockGridConfig, state: StockGridState, found: list[SGSession], rep: StockGridReport) -> None:
    live = sum(s.end is None for s in state.sessions)
    for s in found:
        if live >= cfg.max_sessions:
            rep.lines.append(f"⏭ {s.sym}: сигнал {_day(s.signal_t)}, ячеек нет")
            continue
        state.sessions.append(s)
        live += 1
        rep.lines.append(f"🟢 сетка {s.sym} сигнал {_day(s.signal_t)} | уровень {s.level:.4g}, база {s.base:.4g} | "
                         f"ATR {100 * s.atr_pct:.1f}% | шаг {100 * cfg.step:.1f}% | старт — open следующего дня | "
                         f"ячейка ${cfg.slot:,.0f}")


def load_bars(deps: StockGridDeps, yfs: set[str], rep: StockGridReport) -> dict[str, list[Bar]]:
    out = {}
    for yf in sorted(yfs):
        try:
            d1 = deps.bars(yf)
        except Exception as e:                         # снята / сбой Yahoo — без бумаги
            rep.errors.append(f"{yf}: {e}")
            continue
        if d1:
            out[yf] = d1
    return out


def run_cycle(cfg: StockGridConfig, deps: StockGridDeps) -> StockGridReport:
    """Раз в сутки после закрытия NYSE: пересчёт живых сессий, затем сигналы дня."""
    rep = StockGridReport()
    state = load_state(cfg)
    universe = deps.universe()
    live_yf = {s.yf for s in state.sessions if s.end is None}
    bars = load_bars(deps, set(universe.values()) | live_yf, rep)
    shorts = deps.real_shorts()
    step_sessions(cfg, state, bars, shorts, rep, deps.minutes, deps.now_ms())
    start_sessions(cfg, state, candidates(cfg, state, universe, bars, shorts), rep)
    save_state(cfg, state)
    return rep


def _bybit_text(s: SGSession) -> str:
    if s.bybit_note:
        return f" | Bybit: {s.bybit_note}"
    if s.bybit_pnl is not None:
        return f" | Bybit {100 * s.bybit_pnl:+.1f}%" + (f" ({s.bybit_exit})" if s.bybit_exit else "")
    return f" | Bybit сейчас {100 * s.bybit_mark:+.1f}%" if s.bybit else ""


def status_text(cfg: StockGridConfig) -> str:
    state = load_state(cfg)
    live = [s for s in state.sessions if s.end is None]
    done = [s for s in state.sessions if s.pnl is not None and s.reason not in VOID]
    usd = sum(s.pnl * s.slot_usd for s in done)
    lines = [f"  баланс ${state.balance:,.2f} (старт ${cfg.start_balance:,.0f}) | сессий {len(live)}/{cfg.max_sessions} | "
             f"закрыто {len(done)}" + (f", итог ${usd:+,.2f}" if done else "")]
    lines += [f"  🟢 {s.sym} " + (f"с {_day(s.start)} | сейчас {100 * s.mark:+.1f}% (${s.mark * s.slot_usd:+.2f}) | уровней "
                                 f"{s.levels}, продаж {s.turns}" + _bybit_text(s) if s.start
                                 else f"сигнал {_day(s.signal_t)}, ждёт открытия") for s in live]
    both = [s for s in done if s.bybit_pnl is not None]
    if both:
        lines.insert(1, f"  Bybit (те же {len(both)} сессий): ${sum(s.bybit_pnl * s.slot_usd for s in both):+,.2f} против "
                        f"Yahoo ${sum(s.pnl * s.slot_usd for s in both):+,.2f}")
    return "\n".join(lines)


def trades_text(cfg: StockGridConfig, limit: int) -> str:
    done = [s for s in load_state(cfg).sessions if s.pnl is not None and s.reason not in VOID]
    rows = [f"  {'✅' if s.pnl > 0 else '❌'} {s.sym} {_day(s.start or s.signal_t)} → {s.reason}, продаж {s.turns} | "
            f"{100 * s.pnl:+.1f}% ${s.pnl * s.slot_usd:+.2f}" + _bybit_text(s) for s in done[-limit:]]
    return f"<b>{cfg.name}</b> — закрытые сессии:\n" + ("\n".join(rows) or "  нет")
