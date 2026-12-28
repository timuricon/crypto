"""
Растущая лонг-сетка 285 — BREAKOUT_TREND_GRID_21_100 и _101_300 без сигнала (раунды 285, 291, 295) и
BREAKOUT_TREND_GRID_LEVEL со стартом по «пробою уровня + закрепу» (296); DRY по решению владельца 08.12. Деньги не
участвуют (REAL для лонг-сеток в боте нет).

Старт level (296, по дневкам, закрытым вчера): уровень — локальный максимум теней (±5 дней) за 120…10 дней до пробоя, не
пробитый закрытием до пробоя, после него откат: минимум теней ≤ уровень × 0.90; пробой — close дня b выше уровня, день
b−1 — не выше; закреп — ещё 2 close выше (вчера — третий день, b = вчера − 2); вчера close > EMA26 и EMA9 > EMA26.
Из нескольких уровней — самый высокий. База сетки — уровень × 0.95. Монета — не чаще раза в 30 дней.

Монеты — места CMC rank_lo…rank_hi на день (без BTC); снимки — отдельный кеш на 360 строк (места до 300).
Старт — раз в сутки после закрытия дня (00:00 UTC + run_after_min): свободные ячейки (≤ max_sessions) заполняются
монетами в случайном порядке (зерно — имя модуля и дата); монета не занята и не стартовала последние cooldown_days дней.
Сессия (r285.grid, 4h): база — минимум теней 31 дневки до старта; уровни — от open первой 4h-свечи дня вниз с шагом step
до базы (3…25; меньше 3 — старт не делается); первая часть — по рынку; каждая часть продаётся на +step от своего уровня
(не в свече её покупки по уровню старта); сетка достраивается вверх за ценой; одновременно держится не больше исходного
числа частей. Выход: close 4h < база × 0.97 (стоп) / закрытие дня с дневной EMA9 < EMA26 (после дня старта) / 90 дней.
Комиссия 0.055% на сторону, проскальзывание 0.05% у рыночных; фандинг — приближённо 0.01% за 8 ч на занятую часть.
Размер: ячейка $1 000 из DRY-баланса $10 000, без реинвеста; итог сессии — доход ячейки в $.
Правило владельца 09.12 (один аккаунт, one-way, кросс-маржа): на монете с живым REAL-шортом (ноги модулей, шорт-сетки)
сетка не стартует; если REAL-шорт открылся на монете с идущей сессией — сессия закрывается по close 4h-свечи, в которой
он открылся (причина «REAL-шорт», вынужденный выход).
Сессия пересчитывается заново от старта по закрытым 4h-свечам каждый час. Паритет с scripts/r285.py —
scripts/test_breakout_trendgrid.py.
Живое исполнение (09.12, после 305 / 305b — пересчёт по 4h завышал доход): при deps.minutes сессия ведётся вперёд по
минутам Bybit (breakout/live_grid.py) — это итог модуля; стоп, EMA, срок и REAL-шорт — те же, на закрытии 4h-свечи.
Пересчёт по 4h остаётся справкой (shadow — «как считал бэктест»), чтобы видеть разницу.
Тень «стоп за сеткой» (владелец 14.12, только справка — модуль торгует как раньше): сетка достраивается вверх, а стоп
остаётся у старой базы; тень — стоп-ордер по цене (минуты Bybit) на нижнем из n0 верхних уровней × stop_x. Срабатывание
тени (или конец сессии, если тень не сработала) записывается в отдельный файл <state_file>.trail.json — старое состояние
не меняется, откат патча его не ломает.
"""
from __future__ import annotations

import json
import math
import random
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from breakout import live_grid
from breakout.config import TrendGridConfig
from breakout.indicators import Bar, ema
from breakout.universe import CapUniverse, Klines

HOUR, H4, DAY = 3_600_000, 14_400_000, 86_400_000
TRAIL_SUFFIX = ".trail.json"
# Группы 325 (k-средних, seed 325): признаки на старте, их среднее / разброс и центры групп 1…8 в z-единицах; группа 0 —
# старт при дневной EMA9 ≤ EMA26. Пересчитано из runs/r325/page_325.json: 1 000 из 1 000 стартов — в своей группе.
GROUP_FEATS = ("ret10", "ret30", "c_e50", "atr", "dd90", "ldist")
GROUP_STATS = ((0.250068, 0.417858), (0.352531, 0.642127), (0.214802, 0.28869), (0.076513, 0.029354),
               (-0.128489, 0.052586), (0.406282, 0.310887))
GROUP_CENTERS = {1: (3.72213, 6.50551, 5.16027, 2.02448, 0.68172, 4.76812),
                 2: (13.92549, 7.07666, 10.26482, 1.78465, 0.59881, 5.82017),
                 3: (-0.38995, -0.43329, -0.54547, -0.76138, -0.85096, -0.65311),
                 4: (-0.27102, -0.33021, -0.36109, -0.74547, 0.6878, -0.49762),
                 5: (-0.25176, -0.28213, -0.30823, 0.39966, -0.58977, -0.22059),
                 6: (0.22123, 0.12931, 0.33374, 0.17494, 1.31867, 0.35821),
                 7: (0.2361, 0.36883, 0.4536, 1.39885, -0.50335, 0.79844),
                 8: (1.59434, 1.94261, 2.05556, 1.71778, 0.14808, 2.35416)}
G1_LABEL = -0.21                       # метка G1 у всех модулей (у модулей A — ещё и условие старта, cfg.g1_dd)
BREADTH_FILE, BREADTH_TOP, BREADTH_MIN_N, BREADTH_KEEP = "trendgrid_breadth.json", 300, 50, 60


# ───────────────────────── данные и состояние ─────────────────────────

@dataclass
class TrendGridDeps:
    h4: Callable[[str], Klines]
    daily: Callable[[str], Klines]
    cap: CapUniverse
    now_ms: Callable[[], int]
    keep_only: Callable[[str, set[str]], None] = lambda name, syms: None   # кэш свечей — монеты живых сессий модуля
    daily_scan: Callable[[str], Klines] | None = None   # дневки без кэша — обход ~280 монет за сигналом level (память)
    real_shorts: Callable[[], dict[str, int]] = lambda: {}  # живые REAL-шорты: монета → время входа, мс (правило 09.12)
    minutes: Callable[[str, int, int], list[Bar]] | None = None   # минуты Bybit (монета, с, по); None — только 4h

    def __post_init__(self) -> None:
        if self.daily_scan is None:
            self.daily_scan = self.daily


@dataclass
class TGSession:
    sym: str
    start: int                         # 00:00 UTC дня старта, мс
    base: float
    place: int
    slot_usd: float
    end: int | None = None
    reason: str | None = None          # стоп / EMA / срок / нет сетки
    pnl: float | None = None           # итог закрытой, доля ячейки (с фандингом)
    mark: float = 0.0                  # «если закрыть сейчас», доля ячейки
    levels: int = 0
    turns: int = 0
    live: dict | None = None           # состояние живой сетки (live_grid.LiveGrid)
    shadow: float | None = None        # пересчёт по закрытым 4h (как бэктест), доля ячейки — справка
    tags: dict | None = None           # метки старта (15.12): dd90, g1, grp, breadth, btc30
    shadow_g: float | None = None      # модули A: геометрическая сетка на том же старте (4h) — справка


@dataclass
class TrendGridState:
    balance: float
    sessions: list[TGSession] = field(default_factory=list)
    last_day: str | None = None        # последний день, для которого сделаны старты


@dataclass
class TrendGridReport:
    lines: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


def load_state(cfg: TrendGridConfig) -> TrendGridState:
    file = Path(cfg.state_file)
    if not file.exists():
        return TrendGridState(cfg.start_balance)
    raw = json.loads(file.read_text(encoding="utf-8"))
    raw["sessions"] = [TGSession(**x) for x in raw["sessions"]]
    return TrendGridState(**raw)


def save_state(cfg: TrendGridConfig, state: TrendGridState) -> None:
    file = Path(cfg.state_file)
    tmp = file.with_suffix(".tmp")
    tmp.write_text(json.dumps(asdict(state), ensure_ascii=False), encoding="utf-8")
    tmp.replace(file)


# ───────────────────────── движок (r285.grid) ─────────────────────────

@dataclass
class Replay:
    reason: str | None                 # None — сессия идёт
    pnl: float                         # без фандинга; у идущей — с закрытием по close последней свечи
    turns: int
    load: float                        # средняя доля занятых частей
    levels: int
    bars: int                          # 4h-свечей в сессии


def step_up(px0: float, cfg: TrendGridConfig, arith: bool) -> Callable[[float], float]:
    """Тейк части и шаг достройки вверх: арифметическая — + px0 × step, геометрическая — × (1 + step)."""
    d = px0 * cfg.step
    return (lambda x: x + d) if arith else (lambda x: x * (1 + cfg.step))


def levels_down(px0: float, base: float, cfg: TrendGridConfig, arith: bool | None = None) -> list[float]:
    arith = cfg.arith if arith is None else arith
    d = px0 * cfg.step
    dn = (lambda x: x - d) if arith else (lambda x: x * (1 - cfg.step))
    lv = [px0]
    while dn(lv[-1]) >= base and len(lv) < cfg.max_lv:
        lv.append(dn(lv[-1]))
    return lv


def dead_after(d1: list[Bar], b4: list[Bar], start: int, days: int) -> int | None:
    """Индекс 4h-свечи (от начала b4), закрывающей первый день сессии (с дня старта, не дальше days дней) с дневной
    EMA9 < EMA26."""
    c = [b.c for b in d1]
    e9, e26 = ema(c, 9), ema(c, 26)
    for d, b in enumerate(d1):
        if b.t < start or b.t > start + days * DAY or e9[d] is None or e26[d] is None or not e9[d] < e26[d]:
            continue
        t_close = b.t + DAY
        return next((k for k, x in enumerate(b4) if x.t + H4 >= t_close), None)
    return None


def replay(b4: list[Bar], base: float, dead: int | None, cfg: TrendGridConfig,
           arith: bool | None = None) -> Replay | None:
    """Сессия с open b4[0] (закрытые 4h-свечи подряд). None — сетки нет (цена у базы или меньше 3 уровней).
    arith — сетка (по умолчанию — как у модуля)."""
    if not b4:
        return Replay(None, 0.0, 0, 0.0, 0, 0)
    arith = cfg.arith if arith is None else arith
    end = cfg.days * 6
    px0 = b4[0].o
    if px0 <= base:
        return None
    up = step_up(px0, cfg, arith)
    lv = levels_down(px0, base, cfg, arith)
    if len(lv) < cfg.min_lv:
        return None
    n0 = len(lv)
    w = 1 / n0
    held: dict[int, float] = {0: px0 * (1 + cfg.slip)}
    pnl, turns, load_sum = -w * cfg.fee, 0, 0.0
    stop = base * cfg.stop_x

    def close_all(px: float) -> float:
        out = px * (1 - cfg.slip)
        return sum(w * ((out - x) / x - cfg.fee) for x in held.values())

    last = min(end, len(b4) - 1)
    for j in range(0, last + 1):
        b = b4[j]
        sold = set()
        for k in sorted(held):
            if (j > 0 or k != 0) and b.h >= up(lv[k]):
                out = max(up(lv[k]), b.o)
                pnl += w * ((out - held[k]) / held[k] - cfg.fee)
                del held[k]
                sold.add(k)
                turns += 1
        top = max(lv)
        while b.h >= up(up(top)):
            lv.append(up(top))
            top = lv[-1]
        for k, x in enumerate(lv):
            if k not in held and k not in sold and len(held) < n0 and b.l <= x and (j > 0 or k != 0):
                held[k] = min(x, b.o) if b.o < x else x
                pnl -= w * cfg.fee
        load_sum += len(held) / n0
        if b.c < stop:
            return Replay("стоп", pnl + close_all(b.c), turns, load_sum / (j + 1), len(lv), j + 1)
        if dead is not None and j >= dead:
            return Replay("EMA", pnl + close_all(b.c), turns, load_sum / (j + 1), len(lv), j + 1)
    reason = "срок" if len(b4) > end else None
    return Replay(reason, pnl + close_all(b4[last].c), turns, load_sum / (last + 1), len(lv), last + 1)


def funding(x: Replay, cfg: TrendGridConfig) -> float:
    return x.bars / 6 * 3 * cfg.fund_8h * x.load


# ───────────────────────── сигнал «пробой уровня + закреп» (r296.signals) ─────────────────────────

SWING, LOOK_MAX, LOOK_MIN, PULL, HOLD = 5, 120, 10, 0.90, 2


def level_signal(d1: list[Bar]) -> float | None:
    """Уровень, если последний закрытый день d1 — день сигнала 296; иначе None."""
    i = len(d1) - 1
    b = i - HOLD
    if i < LOOK_MAX + HOLD + 1:
        return None
    c = [x.c for x in d1]
    e9, e26 = ema(c, 9), ema(c, 26)
    if e26[i] is None or e9[i] is None or not (c[i] > e26[i] and e9[i] > e26[i]):
        return None
    h = [x.h for x in d1]
    best = None
    for k in range(max(SWING, b - LOOK_MAX), b - LOOK_MIN + 1):
        if k + SWING >= len(h) or h[k] != max(h[k - SWING:k + SWING + 1]):
            continue
        lv = h[k]
        if not (c[b] > lv >= c[b - 1] and all(c[j] > lv for j in range(b + 1, i + 1))):
            continue
        if max(c[k + 1:b]) >= lv or min(x.l for x in d1[k + 1:b]) > lv * PULL:
            continue
        best = lv if best is None else max(best, lv)
    return best


# ───────────────────────── цикл ─────────────────────────

def _day(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).date().isoformat()


def forced_cut(b4: list[Bar], short_ts: int | None, start: int) -> tuple[list[Bar], bool] | None:
    """Свечи сессии до вынужденного выхода. (свечи, есть_выход); None — свеча с открытием REAL-шорта ещё не закрыта."""
    if short_ts is None:
        return b4, False
    cut = max(short_ts, start)
    upto = [b for b in b4 if b.t <= cut]
    if not upto or upto[-1].t + H4 <= cut:
        return None
    return upto, True


def _close(cfg: TrendGridConfig, state: TrendGridState, s: TGSession, end: int, reason: str, net: float, turns: int,
           rep: TrendGridReport) -> None:
    s.end, s.reason, s.pnl, s.mark = end, reason, net, net
    if reason in ("нет сетки", "нет свечи старта"):
        return
    usd = s.slot_usd * net
    state.balance += usd
    shadow = f" | по 4h было бы {100 * s.shadow:+.1f}%" if s.shadow is not None and s.live is not None else ""
    if s.shadow_g is not None:
        shadow += f" | G на том же старте (4h) {100 * s.shadow_g:+.1f}%"
    rep.lines.append(f"{'✅' if net > 0 else '❌'} сетка {s.sym} закрыта ({reason}, продаж {turns}) | "
                     f"{100 * net:+.1f}% ячейки ${usd:+.2f}{shadow}")


def step_shadow(cfg: TrendGridConfig, s: TGSession, b4: list[Bar], d1: list[Bar],
                short_ts: int | None) -> tuple[Replay | None, bool] | None:
    """Пересчёт по закрытым 4h (r285.grid). None — ждать (REAL-шорт в незакрытой свече)."""
    cut = forced_cut(b4, short_ts, s.start)
    if cut is None:
        return None
    b4c, forced = cut
    dead = dead_after(d1, b4c, s.start, cfg.days)
    x = replay(b4c, s.base, dead, cfg)
    if x is not None:
        s.shadow = x.pnl - funding(x, cfg)
    if cfg.arith:
        xg = replay(b4c, s.base, dead, cfg, arith=False)
        s.shadow_g = None if xg is None else xg.pnl - funding(xg, cfg)
    return x, forced


def trail_stop(g: live_grid.LiveGrid, stop_x: float) -> float:
    """Тень 14.12: нижний из n0 верхних уровней сетки × stop_x (у недостроенной сетки — нижний уровень)."""
    lv = sorted(g.levels)
    return lv[max(0, len(lv) - g.n0)] * stop_x


def trail_key(s: TGSession) -> str:
    return f"{s.sym}:{s.start}"


def load_trail(cfg: TrendGridConfig) -> dict[str, dict]:
    file = Path(cfg.state_file + TRAIL_SUFFIX)
    try:
        return json.loads(file.read_text(encoding="utf-8")) if file.exists() else {}
    except (OSError, json.JSONDecodeError):
        return {}


def save_trail(cfg: TrendGridConfig, trail: dict[str, dict]) -> None:
    file = Path(cfg.state_file + TRAIL_SUFFIX)
    tmp = file.with_suffix(".tmp_trail")
    tmp.write_text(json.dumps(trail, ensure_ascii=False), encoding="utf-8")
    tmp.replace(file)


def _live_net(cfg: TrendGridConfig, g: live_grid.LiveGrid, px: float) -> float:
    return live_grid.value(g, px, cfg.fee, cfg.slip) - live_grid.days(g) * 3 * cfg.fund_8h * live_grid.load(g)


def step_live(cfg: TrendGridConfig, state: TrendGridState, s: TGSession, deps: TrendGridDeps, b4: list[Bar],
              d1: list[Bar], short_ts: int | None, rep: TrendGridReport) -> None:
    """Минуты Bybit после последней обработанной; решения — на закрытии 4h-свечи (как в движке)."""
    g = live_grid.LiveGrid(**s.live) if s.live else None
    bars = deps.minutes(s.sym, s.start if g is None else g.last_t + live_grid.MIN, deps.now_ms())
    if g is None:
        if not bars:
            return
        if bars[0].t != s.start:
            _close(cfg, state, s, s.start, "нет свечи старта", 0.0, 0, rep)
            return
        g = live_grid.open_grid(bars[0].o, s.base, cfg.step, cfg.min_lv, cfg.max_lv, cfg.fee, cfg.slip, s.start,
                                cfg.arith)
        if g is None:
            _close(cfg, state, s, s.start, "нет сетки", 0.0, 0, rep)
            return
    dead = dead_after(d1, b4, s.start, cfg.days)
    cut = None if short_ts is None else (max(short_ts, s.start) - s.start) // H4
    stop = s.base * cfg.stop_x
    trail, key = load_trail(cfg), trail_key(s)
    for b in bars:
        live_grid.feed(g, b, cfg.step, cfg.fee)
        if key not in trail and b.l <= (ts := trail_stop(g, cfg.stop_x)):     # тень — стоп-ордер по цене, по минутам
            px = b.o if b.o <= ts else ts
            trail[key] = {"end": b.t + live_grid.MIN, "pnl": _live_net(cfg, g, px), "stop": ts, "levels": len(g.levels)}
        if (b.t + live_grid.MIN) % H4:
            continue
        idx = (b.t + live_grid.MIN - s.start) // H4 - 1
        reason = ("стоп" if b.c < stop else "EMA" if dead is not None and idx >= dead
                  else "REAL-шорт" if cut is not None and idx >= cut else "срок" if idx >= cfg.days * 6 else None)
        if reason:
            s.live, s.levels, s.turns = asdict(g), len(g.levels), g.turns
            net = _live_net(cfg, g, b.c)
            if key not in trail:                     # тень не сработала — у неё тот же конец, что у модуля
                trail[key] = {"end": b.t + live_grid.MIN, "pnl": net, "stop": None, "levels": len(g.levels)}
            save_trail(cfg, trail)
            _close(cfg, state, s, b.t + live_grid.MIN, reason, net, g.turns, rep)
            return
    if key in trail:
        save_trail(cfg, trail)
    s.live, s.levels, s.turns = asdict(g), len(g.levels), g.turns
    if bars:
        s.mark = (live_grid.value(g, bars[-1].c, cfg.fee, cfg.slip)
                  - live_grid.days(g) * 3 * cfg.fund_8h * live_grid.load(g))


def step_sessions(cfg: TrendGridConfig, state: TrendGridState, deps: TrendGridDeps, rep: TrendGridReport) -> None:
    shorts = deps.real_shorts()
    for s in state.sessions:
        if s.end is not None:
            continue
        try:
            b4 = [b for b in deps.h4(s.sym).closed if b.t >= s.start]
            d1 = deps.daily(s.sym).closed
        except Exception as e:                       # сеть / Bybit — пересчёт в следующий час
            rep.errors.append(f"{s.sym}: свечи не получены ({e})")
            continue
        if deps.minutes is not None:
            if b4 and b4[0].t == s.start:
                step_shadow(cfg, s, b4, d1, shorts.get(s.sym))
            try:
                step_live(cfg, state, s, deps, b4, d1, shorts.get(s.sym), rep)
            except Exception as e:                   # минуты не получены — догонит в следующий час
                rep.errors.append(f"{s.sym}: минуты не получены ({e})")
            continue
        if not b4:
            continue
        if b4[0].t != s.start:
            _close(cfg, state, s, s.start, "нет свечи старта", 0.0, 0, rep)
            continue
        got = step_shadow(cfg, s, b4, d1, shorts.get(s.sym))
        if got is None:                              # REAL-шорт открылся в идущей 4h-свече — ждём её закрытия
            continue
        x, forced = got
        if x is None:
            _close(cfg, state, s, s.start, "нет сетки", 0.0, 0, rep)
            continue
        net = x.pnl - funding(x, cfg)
        s.mark, s.levels, s.turns = net, x.levels, x.turns
        reason = x.reason or ("REAL-шорт" if forced else None)
        if reason is not None:
            _close(cfg, state, s, b4[x.bars - 1].t + H4, reason, net, x.turns, rep)


def eligible(cfg: TrendGridConfig, state: TrendGridState, deps: TrendGridDeps, day: str, start: int) -> list[tuple[str, int]]:
    """Монеты дня rank_lo…rank_hi (без BTC), не занятые, без старта за cooldown_days и без живого REAL-шорта, в случайном
    порядке (level — по алфавиту)."""
    void = ("нет сетки", "нет свечи старта")
    shorts = deps.real_shorts()
    recent = {s.sym for s in state.sessions
              if s.end is None or (start - s.start < cfg.cooldown_days * DAY and s.reason not in void)}
    top = deps.cap.top(day, cfg.rank_hi)
    out = sorted((s, r) for s, r in top.items() if r >= cfg.rank_lo and s != "BTC" and s not in recent and s not in shorts)
    if cfg.start_mode != "level":                    # level — все сигналы дня по алфавиту (как r296); daily — случайно
        random.Random(f"{cfg.name}|{day}").shuffle(out)
    return out


def start_features(d1: list[Bar], px0: float, base: float) -> dict | None:
    """Признаки 325 на старте по дневкам до вчера включительно: ход 10 / 30 дней, цена от EMA50, ATR14 %, от максимума
    90 дней, высота над базой (лог), EMA9 > EMA26. None — мало истории."""
    i = len(d1) - 1
    if i < 30 or px0 <= base:
        return None
    c = [b.c for b in d1]
    e50, e9, e26 = ema(c, 50)[i], ema(c, 9)[i], ema(c, 26)[i]
    if e50 is None:
        return None
    tr = [max(d1[k].h - d1[k].l, abs(d1[k].h - d1[k - 1].c), abs(d1[k].l - d1[k - 1].c)) for k in range(i - 13, i + 1)]
    return {"ret10": c[i] / c[i - 10] - 1, "ret30": c[i] / c[i - 30] - 1, "c_e50": c[i] / e50 - 1,
            "atr": sum(tr) / 14 / c[i], "dd90": c[i] / max(b.h for b in d1[max(0, i - 89):i + 1]) - 1,
            "ldist": math.log(px0 / base), "up": e9 is not None and e26 is not None and e9 > e26}


def classify(f: dict | None) -> int | None:
    """Группа 325: 0 — EMA9 ≤ EMA26, иначе ближайший центр 1…8 в z-единицах."""
    if f is None:
        return None
    if not f["up"]:
        return 0
    z = [(f[k] - m) / sd for k, (m, sd) in zip(GROUP_FEATS, GROUP_STATS)]
    return min(GROUP_CENTERS, key=lambda g: sum((a - b) ** 2 for a, b in zip(z, GROUP_CENTERS[g])))


def market_breadth(cfg: TrendGridConfig, deps: TrendGridDeps, day: str) -> float | None:
    """Ширина рынка дня day: доля монет мест 1…BREADTH_TOP CMC (без BTC) с close дня выше дневной EMA50 (327 / 328).
    Раз в сутки на все модули — кэш рядом с файлом состояния. None — меньше BREADTH_MIN_N монет со свечами."""
    path = Path(cfg.state_file).with_name(BREADTH_FILE)
    try:
        cache = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    except (OSError, json.JSONDecodeError):
        cache = {}
    if day in cache:
        return cache[day]
    above = total = 0
    for sym in deps.cap.top(day, BREADTH_TOP):
        if sym == "BTC":
            continue
        try:
            d1 = [b for b in deps.daily_scan(sym).closed if b.day <= day]
        except Exception:                            # нет перпа / сеть — без монеты
            continue
        e = ema([b.c for b in d1], 50)
        if len(d1) < 50 or d1[-1].day != day or e[-1] is None:
            continue
        above += d1[-1].c > e[-1]
        total += 1
    if total < BREADTH_MIN_N:
        return None
    cache[day] = above / total
    keep = dict(sorted(cache.items())[-BREADTH_KEEP:])
    tmp = path.with_suffix(".tmp_breadth")
    tmp.write_text(json.dumps(keep), encoding="utf-8")
    tmp.replace(path)
    return cache[day]


def btc_ret30(deps: TrendGridDeps, day: str) -> float | None:
    try:
        d1 = [b for b in deps.daily("BTC").closed if b.day <= day]
    except Exception:
        return None
    return d1[-1].c / d1[-31].c - 1 if len(d1) > 30 and d1[-1].day == day else None


def tags_text(t: dict) -> str:
    """Метки старта одной строкой."""
    pct = lambda x: "—" if x is None else f"{100 * x:+.0f}%"  # noqa: E731
    grp = "—" if t.get("grp") is None else str(t["grp"])
    breadth = "—" if t.get("breadth") is None else f"{100 * t['breadth']:.0f}%"
    return (f"G1 {'да' if t.get('g1') else 'нет'} ({pct(t.get('dd90'))} от макс. 90 дн.) · группа {grp} · "
            f"ширина {breadth} · BTC 30 дн. {pct(t.get('btc30'))}")


def start_sessions(cfg: TrendGridConfig, state: TrendGridState, deps: TrendGridDeps, start: int,
                   rep: TrendGridReport) -> None:
    """Старт с 00:00 UTC дня start: база — минимум теней 31 дневки по вчерашний день включительно."""
    day = _day(start - DAY)
    live = sum(s.end is None for s in state.sessions)
    market: dict[str, float | None] = {}
    for sym, place in eligible(cfg, state, deps, day, start):
        if live >= cfg.max_sessions:
            break
        try:
            fetch = deps.daily_scan if cfg.start_mode == "level" else deps.daily
            d1 = [b for b in fetch(sym).closed if b.t < start]
        except Exception as e:                       # нет свечей — без старта
            rep.errors.append(f"{sym}: {e}")
            continue
        if len(d1) < max(cfg.base_days + 1, 27) or d1[-1].t != start - DAY:
            continue
        if cfg.start_mode == "level":
            lv = level_signal(d1)
            if lv is None:
                continue
            base = lv * cfg.level_stop_x
        else:
            base = min(b.l for b in d1[-(cfg.base_days + 1):])
        if len(levels_down(d1[-1].c, base, cfg)) < cfg.min_lv or d1[-1].c <= base:
            continue
        f = start_features(d1, d1[-1].c, base)
        grp = classify(f)
        if cfg.g1_dd is not None and (f is None or f["dd90"] < cfg.g1_dd):
            continue
        if not market:
            market.update(breadth=market_breadth(cfg, deps, day), btc30=btc_ret30(deps, day))
        need = dict(cfg.breadth_min).get(grp) if grp is not None else None
        if need is not None and (market["breadth"] is None or market["breadth"] < need):
            continue
        tags = {"dd90": None if f is None else f["dd90"], "g1": f is not None and f["dd90"] >= G1_LABEL, "grp": grp,
                "breadth": market["breadth"], "btc30": market["btc30"]}
        state.sessions.append(TGSession(sym, start, base, place, cfg.slot, tags=tags))
        live += 1
        why = "пробой уровня" if cfg.start_mode == "level" else "старт"
        rep.lines.append(f"🟢 сетка {sym} (место {place}) {why} {_day(start)} | база {base:.6g} (−"
                         f"{100 * (1 - base / d1[-1].c):.0f}%) | шаг {100 * cfg.step:.0f}% "
                         f"{'арифм.' if cfg.arith else ''}| ячейка ${cfg.slot:,.0f} | {tags_text(tags)}")
    rep.errors.extend(deps.cap.warnings)
    deps.cap.warnings.clear()


def run_cycle(cfg: TrendGridConfig, deps: TrendGridDeps) -> TrendGridReport:
    """Раз в час: пересчёт живых сессий; раз в сутки (первый цикл после 00:00 UTC) — старты."""
    rep = TrendGridReport()
    state = load_state(cfg)
    step_sessions(cfg, state, deps, rep)
    today = deps.now_ms() // DAY * DAY
    if state.last_day != _day(today):
        start_sessions(cfg, state, deps, today, rep)
        state.last_day = _day(today)
    save_state(cfg, state)
    deps.keep_only(cfg.name, {s.sym for s in state.sessions if s.end is None})
    return rep


def _shadow_text(s: TGSession, trail: dict[str, dict] | None = None) -> str:
    out = f" | по 4h {100 * s.shadow:+.1f}%" if s.live is not None and s.shadow is not None else ""
    if s.shadow_g is not None:
        out += f" | G {100 * s.shadow_g:+.1f}%"
    if s.tags:
        out += " | " + tags_text(s.tags)
    t = (trail or {}).get(trail_key(s))
    if t is not None:
        out += f" | стоп за сеткой: {'вышла' if t.get('stop') else 'как модуль'} {100 * t['pnl']:+.1f}%"
    elif s.end is None and s.live:
        g = live_grid.LiveGrid(**s.live)
        out += f" | стоп за сеткой {trail_stop(g, 0.97):.6g}"
    return out


def status_text(cfg: TrendGridConfig) -> str:
    state, trail = load_state(cfg), load_trail(cfg)
    live = [s for s in state.sessions if s.end is None]
    done = [s for s in state.sessions if s.pnl is not None and s.reason not in ("нет сетки", "нет свечи старта")]
    usd = sum(s.pnl * s.slot_usd for s in done)
    lines = [f"  баланс ${state.balance:,.2f} (старт ${cfg.start_balance:,.0f}) | сессий {len(live)}/{cfg.max_sessions} | "
             f"закрыто {len(done)}" + (f", итог ${usd:+,.2f}" if done else "")]
    lines += [f"  🟢 {s.sym} (место {s.place}) с {_day(s.start)} | сейчас {100 * s.mark:+.1f}% (${s.mark * s.slot_usd:+.2f}) "
              f"| уровней {s.levels}, продаж {s.turns}" + _shadow_text(s, trail) for s in live]
    tr = [trail[k]["pnl"] for k in (trail_key(s) for s in done) if k in trail]
    if tr:
        lines.append(f"  тень «стоп за сеткой»: закрытых {len(tr)}, итог ${sum(tr) * cfg.slot:+,.2f} "
                     f"против модуля ${sum(s.pnl * s.slot_usd for s in done if trail_key(s) in trail):+,.2f}")
    return "\n".join(lines)


def trades_text(cfg: TrendGridConfig, limit: int) -> str:
    trail = load_trail(cfg)
    done = [s for s in load_state(cfg).sessions if s.pnl is not None and s.reason not in ("нет сетки", "нет свечи старта")]
    rows = [f"  {'✅' if s.pnl > 0 else '❌'} {s.sym} {_day(s.start)} → {s.reason}, продаж {s.turns} | "
            f"{100 * s.pnl:+.1f}% ${s.pnl * s.slot_usd:+.2f}" + _shadow_text(s, trail) for s in done[-limit:]]
    return f"<b>{cfg.name}</b> — закрытые сессии:\n" + ("\n".join(rows) or "  нет")
