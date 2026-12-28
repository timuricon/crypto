"""
Живое исполнение DRY-сеток по минутным свечам Bybit (09.12; владелец: «смотреть в DRY по открытым позициям»).

Зачем: пересчёт сетки по закрытым 4h / дневным свечам не знает порядка цен внутри свечи (305 / 305b: уровень,
появившийся по максимуму свечи, «покупался» в той же свече — доход завышен в разы). Здесь сетка ведётся вперёд по
минутам: каждая минута — как свеча движка r285 (продажи → достройка вверх → покупки), уровень, появившийся по
максимуму минуты, становится заявкой только со следующей минуты. Остаток неопределённости — внутри одной минуты.

Свечи не хранятся: каждый прогон докачивает минуты после last_t (≈ 60 за час на сессию) и сразу их обрабатывает; в
состоянии сессии — только уровни, части и итог.
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from breakout.indicators import Bar

MIN = 60_000
PAGE = 1000


@dataclass
class LiveGrid:
    levels: list[float]
    n0: int
    held: dict[str, float]             # индекс уровня (строкой — JSON) → цена покупки
    pnl: float                         # реализованное, доля ячейки
    turns: int
    first_t: int                       # начало минуты старта
    last_t: int                        # начало последней обработанной минуты
    load_sum: float = 0.0              # сумма занятой доли по минутам
    minutes: int = 0
    d: float = 0.0                     # арифметическая сетка (325): шаг и тейк — эта сумма; 0 — геометрическая


def open_grid(px0: float, base: float, step: float, min_lv: int, max_lv: int, fee: float, slip: float,
              t0: int, arith: bool = False) -> LiveGrid | None:
    """Сетка от open минуты старта вниз до базы; первая часть — по рынку. None — цена у базы или уровней меньше min_lv.
    arith — арифметическая: шаг и тейк — сумма px0 × step (325)."""
    if px0 <= base:
        return None
    d = px0 * step if arith else 0.0
    lv = [px0]
    while (lv[-1] - d if d else lv[-1] * (1 - step)) >= base and len(lv) < max_lv:
        lv.append(lv[-1] - d if d else lv[-1] * (1 - step))
    if len(lv) < min_lv:
        return None
    return LiveGrid(lv, len(lv), {"0": px0 * (1 + slip)}, -fee / len(lv), 0, t0, t0 - MIN, d=d)


def up(g: LiveGrid, x: float, step: float) -> float:
    """Тейк части уровня x и шаг достройки вверх: + d у арифметической, × (1 + step) у геометрической."""
    return x + g.d if g.d else x * (1 + step)


def feed(g: LiveGrid, b: Bar, step: float, fee: float) -> None:
    """Одна минута: продажи (не уровня старта в минуту старта) → достройка вверх → покупки старых уровней (строго)."""
    if b.t <= g.last_t:
        return
    w, first = 1 / g.n0, b.t == g.first_t
    sold = set()
    for k in sorted(g.held, key=int):
        i = int(k)
        if (not first or i != 0) and b.h >= up(g, g.levels[i], step):
            g.pnl += w * ((max(up(g, g.levels[i], step), b.o) - g.held[k]) / g.held[k] - fee)
            del g.held[k]
            sold.add(i)
            g.turns += 1
    top, grown = max(g.levels), len(g.levels)
    while b.h >= up(g, up(g, top, step), step):
        g.levels.append(up(g, top, step))
        top = g.levels[-1]
    for i, x in enumerate(g.levels[:grown]):
        if str(i) not in g.held and i not in sold and len(g.held) < g.n0 and b.l <= x and (not first or i != 0):
            g.held[str(i)] = min(x, b.o) if b.o < x else x
            g.pnl -= w * fee
    g.load_sum += len(g.held) / g.n0
    g.minutes += 1
    g.last_t = b.t


def value(g: LiveGrid, px: float, fee: float, slip: float) -> float:
    """Итог, если закрыть всё по px (рынком): реализованное + открытые части."""
    w, out = 1 / g.n0, px * (1 - slip)
    return g.pnl + sum(w * ((out - x) / x - fee) for x in g.held.values())


def load(g: LiveGrid) -> float:
    return g.load_sum / g.minutes if g.minutes else 0.0


def days(g: LiveGrid) -> float:
    return g.minutes / 1440


def minute_bars(get: Callable[[str, dict, str], dict], symbol: str, start: int, now: int) -> list[Bar]:
    """Закрытые минуты Bybit (linear) с start до now: запрос вперёд от start кусками по 1000 (без end — иначе Bybit
    отдаёт хвост окна). get — breakout.data.bybit_public(path, params, what)."""
    sym = symbol if symbol.endswith("USDT") else symbol + "USDT"
    out: dict[int, Bar] = {}
    cursor = start
    while cursor + MIN <= now:
        data = get("/v5/market/kline", {"category": "linear", "symbol": sym, "interval": "1", "start": cursor,
                                        "limit": PAGE}, f"минуты {sym}")
        rows = data.get("result", {}).get("list", [])
        if not rows:
            break
        for r in rows:
            t = int(r[0])
            if start <= t and t + MIN <= now:
                out[t] = Bar(t, "", float(r[1]), float(r[2]), float(r[3]), float(r[4]))
        newest = max(int(r[0]) for r in rows)
        if newest < cursor or len(rows) < PAGE:
            break
        cursor = newest + MIN
    return [out[t] for t in sorted(out)]
