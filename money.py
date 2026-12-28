"""
Деньги по модулям (/breakout real money, 27.12): сколько каждый заработал на бирже, что сейчас в открытых сделках и обычно ли это.

Границы — раунд 466: все серии из N сделок подряд по расчёту с 2018 года, как в боте (занятые монеты, общий лимит риска). «Обычно» — туда попадают 8 серий
из 10, хуже «редкости» — 2 из 100. Записаны в долях риска сделки (у ботов усреднения — депозита); в доллары переводит средний риск самих сделок.
Только чтение: журнал, состояние сеток, позиции и цены биржи.
"""
from __future__ import annotations

import statistics
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from breakout import grid_real, journal, sides
from breakout.config import AVG_GRIDS, GRID_REAL, MODULES, NONSTOPS

if TYPE_CHECKING:
    from breakout.exchange import BybitClient, LivePosition

WEEK_MS = 7 * 86_400_000
FEW = 5                            # сделок меньше — судить рано
SLIP = 0.1                         # проскальзывание стопа на бирже, R на сделку: в расчёте его нет
OPEN = ("opening", "open", "closing")
Edge = tuple[int, float, float, float]             # сделок подряд; хуже — редкость; обычно от; обычно до
USUAL: dict[str, tuple[Edge, ...]] = {
    "BREAKOUT_LONG_GRID_KPLUS": (
        (1, -0.41, -0.04, 0.14), (2, -0.83, -0.07, 0.23), (3, -0.92, -0.1, 0.34), (5, -1.07, -0.14, 0.51), (8, -1.58, -0.22, 0.77),
        (12, -1.87, -0.31, 1), (20, -1.85, -0.57, 1.56), (30, -1.7, -0.51, 2.03), (50, -1.83, -0.57, 3.49), (80, -2.45, -0.35, 9.02)),
    "BREAKOUT_CROSS_4H": (
        (1, -1.18, -1.1, 3.02), (2, -2.28, -2.18, 6.03), (3, -3.38, -3.23, 8.98), (5, -5.61, -5.3, 11.02), (8, -8.65, -6.91, 13.31),
        (12, -12.25, -7.66, 17.66), (20, -16.78, -7.62, 24.47), (30, -19.27, -7.15, 32.61), (50, -11.89, -0.63, 43.97),
        (80, -4.34, 8.94, 59.18)),
    "BREAKOUT_DEEP_SHORT_4H": (
        (1, -1.12, -1.07, 2.53), (2, -2.2, -2.13, 4.84), (3, -3.27, -3.16, 6.4), (5, -5.39, -5.17, 10.05), (8, -8.43, -7.44, 14.13),
        (12, -12.3, -9.89, 18.88), (20, -17.76, -13.43, 28.53), (30, -25.79, -17.84, 36.17), (50, -37.37, -22.72, 51.39),
        (80, -41.06, -24.6, 65.02)),
    "BREAKOUT_YOUNG_SHORT_4H": (
        (1, -1.15, -1.09, 3.36), (2, -2.24, -2.16, 6.7), (3, -3.33, -3.23, 9.86), (5, -5.53, -5.33, 15.89), (8, -8.77, -8.47, 25.26),
        (12, -13.02, -11.42, 37.11), (20, -21.21, -12.35, 49.28), (30, -23.86, -15.02, 56.53), (50, -25.3, -15.85, 100.57),
        (80, -20.43, 2.43, 127.94)),
    "BREAKOUT_CRYPTO_4H": (
        (1, -1.05, -1.03, 3.47), (2, -2.08, -1.91, 7.09), (3, -3.09, -2.52, 9.71), (5, -4.74, -3.75, 15.81), (8, -6.63, -4.88, 30.91),
        (12, -8.58, -5.88, 43.83), (20, -13.98, -7.31, 68.14), (30, -14.01, -2.77, 74.94), (50, 8.77, 21.21, 95.42),
        (80, 49.06, 65.51, 142.52)),
    "BREAKOUT_STRONG_LONG": (
        (1, -0.68, -0.39, 0.97), (2, -1.08, -0.7, 2.05), (3, -1.47, -1.02, 2.55), (5, -2.18, -1.5, 4.03), (8, -3.13, -2.13, 6.27),
        (12, -4.19, -2.73, 7.73), (20, -5.26, -2.9, 12.1), (30, -5.68, -2.88, 15.84), (50, -5.25, -1.77, 29.35),
        (80, -0.95, 1.89, 31.55)),
    "BREAKOUT_GOLD_BTC": (
        (1, -1.22, -1.16, 17.09), (2, -2.33, -2.25, 22.49), (3, -3.48, -3.31, 54.08), (5, -5.69, -2.89, 64.67),
        (8, -5.96, -3.08, 70.65), (12, -3.1, 13.04, 75.15), (20, 18.74, 54.44, 131.6), (30, 73.13, 73.41, 189.85)),
    "BREAKOUT_STOCK_TOP10": (
        (1, -0.93, -0.28, 0.29), (2, -1.04, -0.46, 0.54), (3, -1.19, -0.57, 0.72), (5, -1.45, -0.73, 1.04), (8, -1.74, -0.8, 1.43),
        (12, -2.12, -0.9, 1.92), (20, -2.14, -0.91, 2.66), (30, -1.93, -0.69, 3.25), (50, -0.91, 0, 4.13), (80, 0.1, 1.22, 5.51)),
    "BREAKOUT_NONSTOP_SHORT": (
        (1, -0.37, -0.01, 0.07), (2, -0.38, -0.05, 0.12), (3, -0.39, -0.11, 0.15), (5, -0.42, -0.22, 0.21), (8, -0.48, -0.26, 0.29),
        (12, -0.55, -0.27, 0.39), (20, -0.64, -0.31, 0.55), (30, -0.62, -0.29, 0.72), (50, -0.59, -0.28, 1.04),
        (80, -0.68, -0.27, 1.48)),
    "BREAKOUT_NONSTOP_LONG": (
        (1, -0.22, -0.13, 0.19), (2, -0.28, -0.11, 0.31), (3, -0.35, -0.12, 0.43), (5, -0.37, -0.11, 0.63), (8, -0.32, -0.09, 0.93),
        (12, -0.34, 0, 1.29), (20, -0.28, 0.17, 1.85), (30, -0.11, 0.38, 2.66), (50, 0.37, 1.03, 4.17), (80, 1.86, 2.62, 6.42)),
    "BREAKOUT_AVG_GRID": (
        (1, 0, 0, 0.03), (2, 0, 0, 0.05), (3, 0.01, 0.01, 0.07), (5, 0.01, 0.02, 0.1), (8, 0.03, 0.04, 0.16), (12, 0.06, 0.07, 0.22),
        (20, 0.12, 0.15, 0.33), (30, 0.2, 0.24, 0.44), (50, 0.4, 0.44, 0.7), (80, 0.72, 0.81, 1.07)),
}


@dataclass(frozen=True)
class Deal:
    ts: int                       # закрытие, мс
    cash: float                   # $ по бирже
    risk: float                   # $ на 1R; у бота усреднения — депозит места


@dataclass
class Tally:
    """Итог модуля на бирже."""
    closed: list[Deal] = field(default_factory=list)
    open_count: int = 0
    open_cash: float = 0.0


def usual(module: str, n: int) -> Edge | None:
    """Границы для n сделок подряд; сделок больше, чем в таблице, — для стольких последних, сколько в ней есть."""
    rows = USUAL.get(module, ())
    if n < 1 or not rows:
        return None
    if n >= rows[-1][0]:
        return rows[-1]
    a, b = next((a, b) for a, b in zip(rows, rows[1:]) if a[0] <= n < b[0])
    part = (n - a[0]) / (b[0] - a[0])
    rare, low, high = (x + part * (y - x) for x, y in zip(a[1:], b[1:]))
    return n, rare, low, high


def leg_tally(module: str, client: "BybitClient | None") -> Tally:
    """Модуль со сделками журнала (ноги REAL)."""
    out = Tally()
    for p in journal.load_real(module, ("closed",)):
        if p.real_pnl is not None and p.real_qty and p.risk:
            out.closed.append(Deal(p.real_exit_ts or 0, p.real_pnl, p.real_qty * p.risk))
    for p in journal.load_real(module, OPEN):
        out.open_count += 1
        if client and p.real_entry and p.real_qty:
            out.open_cash += p.sign * p.real_qty * (client.last_price(p.symbol) - p.real_entry)
    return out


def stake(s: grid_real.RealGrid) -> float:
    """$ на 1R сессии; у бота усреднения — депозит места."""
    if s.kind == "AVG":
        return AVG_GRIDS[s.model].deposit
    if s.kind == "NS":
        return NONSTOPS[s.model].deposit
    return s.unit if s.kind == "KP" else s.worst_cash


def grid_tally(model: str, client: "BybitClient | None", live: "dict[str, LivePosition]") -> Tally:
    """Сетка или бот усреднения: закрытые сессии и открытые — деньги биржи плюс позиция по нынешней цене."""
    out = Tally()
    for s in grid_real.load_book().sessions:
        if s.model != model:
            continue
        if s.status == "closed":
            out.closed.append(Deal(s.close_ts, s.pnl, stake(s)))
            continue
        out.open_count, out.open_cash = out.open_count + 1, out.open_cash + s.pnl
        here = sides.find(live, s.symbol, s.direction)
        if client and here:
            out.open_cash += (1 if s.direction == "LONG" else -1) * here.size * (client.last_price(s.symbol) - here.avg_price)
    return out


def dollars(x: float) -> str:
    return f"{round(x):+d}" if round(x) else "0"


def verdict(module: str, closed: list[Deal]) -> str:
    """Обычно ли столько за столько сделок."""
    edge = usual(module, len(closed))
    if edge is None:
        return ""
    n, rare, low, high = edge
    slack = SLIP * n if module in MODULES else 0.0          # у ног — стоп по рынку; у сеток он редкий
    last = sorted(closed, key=lambda d: d.ts)[-n:]
    got, unit = sum(d.cash / d.risk for d in last), statistics.mean(d.risk for d in last)
    word = ("судить рано" if n < FEW else "🛑 так плохо бывает в 2 случаях из 100" if got < rare - slack else "⚠️ хуже обычного" if got < low - slack
            else "лучше обычного" if got > high else "в норме")
    return f" — {word}, обычно от {dollars(low * unit)} до {dollars(high * unit)}" + (f" за последние {n}" if n < len(closed) else "")


def line(module: str, t: Tally, priced: bool) -> str:
    head = f"  {module.removeprefix('BREAKOUT_')}: "
    head += f"закрыто {len(t.closed)}, {sum(d.cash for d in t.closed):+.2f} ${verdict(module, t.closed)}" if t.closed else "закрытых ещё нет"
    return head + (f" | открыто {t.open_count}" + (f": {t.open_cash:+.2f} $" if priced else "") if t.open_count else "")


def text(client: "BybitClient | None", now: int | None = None) -> str:
    """Сообщение владельцу; без client — без открытых сделок по нынешней цене (недельный отчёт работает без ключей биржи)."""
    now = int(time.time() * 1000) if now is None else now
    live = client.positions() if client else {}
    tallies = {m: leg_tally(m, client) for m in MODULES} | {m: grid_tally(m, client, live) for m in GRID_REAL}
    busy = {m: t for m, t in tallies.items() if t.closed or t.open_count}
    on = [m for m in tallies if m not in busy and (journal.get_state(m).real if m in MODULES else grid_real.enabled(m))]
    done = [d for t in busy.values() for d in t.closed]
    week = sum(d.cash for d in done if d.ts >= now - WEEK_MS)
    total = f"<b>Всего</b>: закрыто {len(done)}, {sum(d.cash for d in done):+.2f} $; за 7 дней {week:+.2f} $"
    if client:
        total += f"; в открытых {sum(t.open_cash for t in busy.values()):+.2f} $"
    lines = ["💵 <b>Деньги по модулям</b> (по бирже, с комиссиями)", *(line(m, t, client is not None) for m, t in busy.items()), total]
    if on:
        lines.append(f"Включены, сделок ещё не было: {', '.join(m.removeprefix('BREAKOUT_') for m in on)}")
    return "\n".join([*lines, "«Обычно» — 8 случаев из 10 по расчёту с 2018 года за столько же сделок подряд."])
