"""
REAL-сетки (владелец 25.11: «сетка — давай код», вариант А — лимитные ордера на уровнях, как в модели).

A7 — BREAKOUT_GRID_MAJORS на 8 монетах счёта J (раунды 137 / 144 / 145): лонг, коридор ±4 ATR, шаг 0.5 ATR, база + 7
  страховочных × 1.2, тейк +0.5 ATR от средней, ×2, 168 ч; депозит = min(5%, 1% / a7_worst(ATR%)) капитала — худший
  случай сессии ≤ 1% по-честному (a7_worst; в счёте J — 3.58 × ATR%, занижение, раунд 164); допуск G2 — риск REAL-ног
  + худший случай живых сессий + новой ≤ 8% капитала; ≤ 3 сессий.
K  — BREAKOUT_SHORT_GRID_K (154r): шорт, 21 уровень от P0 × (1 − lo_h) до P0 × (1 + hi_h), ×3, 14 дней; маржа
  min(5%, 1% / W) капитала (W — худший случай short_grid.worst); тот же допуск; ≤ 3 сессий.

Старт — DRY-модель открыла сессию (строка ladders A7 / сессия JSON K), с её старта прошло ≤ start_late_ms, монета
  свободна (нет позиции на бирже, REAL-ноги BREAKOUT и другой REAL-сетки по тому же активу). P0 — цена биржи в момент
  старта: коридор и уровни — от неё, ATR% и края коридора в долях — модели. Объёмы к лоту биржи; меньше минимума —
  до минимума, если ≤ ×1.25 (правило 142), иначе сессия пропускается (при $871 так будет часто: K — с ~$2.5k).
Исполнение — заданное состояние, каждые 5 минут (REAL-сверка):
  исполнения биржи → состояние сессии → выход → нужные лимитки (GTC; лишние снимаются, недостающие ставятся; цена
  уже за уровнем — исполнится сразу и лучше уровня).
  A7: база по рынку со стопом позиции на нижнем крае коридора; страховочные — лимитки на покупку; тейк — reduce-only
      лимитка на всю позицию по средней биржи + 0.5 ATR; позиция ушла в ноль по тейку — новая сделка с рынка;
      цена ≥ верхнего края — закрыть, конец; срок 168 ч.
  K:  начальный шорт по рынку на ячейки ниже P0; открытая ячейка — reduce-only покупка на её нижнем уровне, закрытая —
      продажа на верхнем (верхнюю ячейку модель не продаёт); стоп позиции — шаг над верхом коридора; цена ≤ шага под
      низом — конец; срок 14 дней.
  Стоп позиции сработал (закрытие не нашим ордером) или цена за нижним краем — STOP.
Итог сессии — closed-pnl биржи (комиссии внутри), копится каждую сверку (окно Bybit — 7 дней).
Состояние — JSON-файл grid_real.json (атомарная запись). Модуль не импортирует real.py (нет цикла): блокировки входов,
  риск ног и занятые активы передаёт вызывающий.
"""
from __future__ import annotations

import json
import re
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from breakout import journal, sides
from breakout.config import GRID_REAL, REAL_G2_MAX, REAL_GROSS_MAX, SHORT_GRIDS, GridRealConfig, state_path
from breakout.exchange import BybitClient, Instrument, LivePosition, sized_qty
from breakout.ladder import GRID_CORRIDOR_ATR, GRID_LEVERAGE, GRID_MULT, GRID_ORDERS, GRID_STEP_ATR, GRID_TP_ATR, GRID_UNITS

if TYPE_CHECKING:
    from breakout.real import RealReport

STATE_FILE = "grid_real.json"
HOUR = 3_600_000
K_LEVELS, K_LEVERAGE = 21, 3
K_CELLS = K_LEVELS - 1
TRIGGER = "LastPrice"                 # модель — по свечам последней цены
FILLED = 0.999                        # ордер исполнен, если исполнено ≥ 99.9% объёма
FEE_PAD = 0.001                       # комиссии в худшем случае: мейкер уровней + тейкер закрытия ≈ 0.1% номинала
SETTLE_MS = 30 * 60_000               # после закрытия — ждать запись closed-pnl не дольше
SEEN_KEEP = 500
_U = [1.0] + [GRID_MULT ** k for k in range(1, GRID_ORDERS + 1)]


def a7_worst(atr_pct: float) -> float:
    """Худший случай сессии A7 на $1 депозита: сделка начата у самого верхнего края коридора (после тейков цена
    дошла почти до P0 + 4 ATR), все 8 ордеров исполнены, стоп на P0 − 4 ATR; монет на $ — по цене уровня; кросс-маржа —
    ликвидации нет (24.11: формула счёта J 3.58 × ATR% брала начало сделки у P0 и $ вместо монет — занижала в 1.2–2.6
    раза; раунд 164)."""
    a = atr_pct
    first, lo = 1 + GRID_CORRIDOR_ATR * a, 1 - GRID_CORRIDOR_ATR * a
    levels = [first - GRID_STEP_ATR * a * k for k in range(len(_U))]
    return GRID_LEVERAGE * (sum(u * max(0.0, lv - lo) / lv for u, lv in zip(_U, levels)) / sum(_U) + FEE_PAD)


@dataclass
class OrderSpec:
    tag: str                  # A7: d<сделка>s<уровень> | d<сделка>tp; K: c<ячейка>b | c<ячейка>s
    side: str                 # Buy | Sell
    price: float
    qty: float
    reduce: bool
    filled: float = 0.0
    gone_ts: int = 0              # kpdup: когда ордер исчез со стакана без пришедшего исполнения


@dataclass
class RealGrid:
    id: int
    kind: str                 # A7 | K
    model: str
    ref: str                  # сессия модели
    symbol: str
    direction: str            # LONG (A7) | SHORT (K)
    start_ts: int
    end_ts: int               # конец по сроку
    p0: float
    lo: float                 # A7: стоп (низ коридора); K: нижний уровень
    hi: float                 # A7: выход вверх; K: верхний уровень
    step: float               # A7: 0.5 ATR; K: шаг уровней
    unit: float               # A7: $ базы; K: монет на ячейку
    worst_cash: float
    status: str = "open"      # open | closing | settling (позиции нет, ждём closed-pnl ≤ 30 мин) | closed
    reason: str | None = None
    deal: int = 0             # A7: номер сделки; K: 1 — начальный шорт сделан
    first: float = 0.0        # A7: цена базы текущей сделки (0 — ещё не прочитана с биржи)
    deals: int = 0            # A7: тейков
    held: list[bool] = field(default_factory=list)
    orders: dict[str, OrderSpec] = field(default_factory=dict)
    exec_ts: int = 0
    opened_ts: int = 0        # первое исполнение своего ордера: чужие исполнения и closed-pnl раньше — не сессии
    exec_seen: list[str] = field(default_factory=list)
    pnl: float = 0.0
    pnl_ts: int = 0
    seq: int = 0
    note: str | None = None
    notional: float = 0.0     # номинал всей сетки, $ (A7: депозит × плечо; K: ячейка × сумма уровней) — в потолок счёта
    size_bad: int = 0         # K: сверок подряд, где позиция биржи ≠ ячейкам
    close_ts: int = 0
    atr_pct: float = 0.0      # KP: ATRд модели на старте (доля цены)
    stop_frac: float = 0.0    # KP: стоп сделки — доля от цены базы, min(4 ATRд, 60%)
    parts: list[float] = field(default_factory=list)    # KP: $ частей сделки (модель), до минимума — при ордере
    frozen: bool = False      # KP: докупки отменены риск-менеджером — после тейка конец сессии
    risk_filled: float = 0.0  # KP: риск исполненного до стопа, $ (общий лимит 322)
    risk_next: float = 0.0    # KP: риск следующей докупки до стопа, $
    next_ts: int = 0          # KP: новая сделка не раньше (час после исполнения тейка)
    take_atr: float = 0.5     # KP: тейк сессии, ATRд от средней; у сессий до patch_kptake — 0.5
    deal_ts: int = 0          # NS: начало идущей сделки; 0 — место ждёт входа
    day_ts: int = 0           # NS: сутки, на открытии которых уже проверен убыток места

    @property
    def close_side(self) -> str:
        return "Sell" if self.direction == "LONG" else "Buy"

    @property
    def stop_px(self) -> float:
        if self.kind in ("KP", "AVG"):            # стоп сделки — от цены её базы (до базы — от цены старта)
            return (self.first or self.p0) * (1 - self.stop_frac)
        if self.kind == "NS":
            return (self.first or self.p0) * (1 + self.stop_frac * (1 if self.direction == "SHORT" else -1))
        return self.lo if self.kind == "A7" else self.hi + self.step

    def level(self, k: int) -> float:
        return self.lo + self.step * k


@dataclass
class GridBook:
    sessions: list[RealGrid] = field(default_factory=list)
    seen: list[str] = field(default_factory=list)       # сессии модели, уже разобранные (начаты или пропущены)
    next_id: int = 1
    skips: dict[str, str] = field(default_factory=dict)  # сессия модели → почему REAL её не начал (для сверки)


@dataclass(frozen=True)
class ModelStart:
    ref: str
    symbol: str
    start_ts: int
    end_ts: int
    atr_pct: float = 0.0      # A7
    lo_h: float = 0.0         # K
    hi_h: float = 0.0         # K
    take: float = 0.5         # KP: тейк сессии модели, ATRд


def _now_ms() -> int:
    return int(time.time() * 1000)


# ───────────────────────── состояние ─────────────────────────

def load_book(path: str | None = None) -> GridBook:
    file = Path(path or state_path(STATE_FILE))
    if not file.exists():
        return GridBook()
    try:
        raw = json.loads(file.read_text(encoding="utf-8"))
    except ValueError as e:                    # битый файл: сверка ставит guard_failed — входы REAL стоп, тревога
        raise RuntimeError(f"{file.name} повреждён ({e}) — REAL-сетки не читаются, нужен разбор") from e
    sessions = []
    for s in raw["sessions"]:
        s["orders"] = {k: OrderSpec(**v) for k, v in s["orders"].items()}
        sessions.append(RealGrid(**s))
    return GridBook(sessions, raw["seen"], raw["next_id"], raw.get("skips", {}))


def save_book(book: GridBook, path: str | None = None) -> None:
    file = Path(path or state_path(STATE_FILE))
    tmp = file.with_suffix(".tmp")
    tmp.write_text(json.dumps(asdict(book), ensure_ascii=False), encoding="utf-8")
    tmp.replace(file)


def live(book: GridBook) -> list[RealGrid]:
    return [s for s in book.sessions if s.status != "closed"]


def holding(book: GridBook) -> list[RealGrid]:
    """Сессии, у которых может быть позиция или ордера на бирже (без «settling» — там только ожидание итога)."""
    return [s for s in book.sessions if s.status in ("open", "closing")]


def busy_symbols() -> set[str]:
    """Активы живых REAL-сеток (для правила «одна позиция на актив» REAL-ног)."""
    return {s.symbol for s in live(load_book())}


def busy_places() -> set[str]:
    """Монеты живых REAL-сеток со стороной: «EDEN:SHORT»."""
    return {sides.place(s.symbol, s.direction) for s in live(load_book())}


def busy_spots() -> set[str]:
    """Они же во всех написаниях, какими позиция может быть подписана на бирже (sides.spots)."""
    return {x for s in live(load_book()) for x in sides.spots(s.symbol, s.direction)}


def risk_cash(s: RealGrid) -> float:
    """Риск сессии для лимита счёта, $: K+ — исполненное + следующая докупка до стопа (322); A7 / K — худший случай."""
    if s.kind in ("AVG", "NS"):                   # своя граница (grid_avg.size, nonstop.size), не общий лимит 8%
        return 0.0
    if s.kind == "KP":
        return s.risk_filled + (0.0 if s.frozen else s.risk_next)
    return s.worst_cash


def reserve_cash() -> float:
    """Риск живых REAL-сеток, $ (входит в потолок открытого риска счёта): A7 / K — худший случай, K+ — risk_cash."""
    return sum(risk_cash(s) for s in holding(load_book()))


def freeze_one(client: BybitClient | None, report: "RealReport") -> bool:
    """Заморозить докупки самой слабой сессии K+ (место для входа модуля, 322). → False — замораживать некого."""
    from breakout import grid_kp
    book = load_book()
    s = grid_kp.weakest(holding(book))
    if s is None:
        return False
    grid_kp.freeze(s, client, report)
    save_book(book)
    return True


def any_live() -> bool:
    return bool(holding(load_book()))


def potential_notional() -> float:
    """Номинал живых сеток, если исполнятся все уровни, $ (аудит Qwen 25.11: потолок номинала видел только позиции)."""
    return sum(s.notional for s in holding(load_book()))


def enabled(model: str) -> bool:
    return journal.get_state(model).real


# ───────────────────────── старт сессии ─────────────────────────

def model_starts(cfg: GridRealConfig, now: int, client: BybitClient | None = None,
                 report: "RealReport | None" = None, book: GridBook | None = None) -> list[ModelStart]:
    """Свежие сессии DRY-модели (старт ≤ now ≤ старт + start_late_ms) на монетах REAL-варианта; AVG и NS — свои сигналы."""
    if cfg.kind == "AVG":
        from breakout import grid_avg
        return grid_avg.model_starts(cfg, now, grid_avg.live_feed(client), report)
    if cfg.kind == "NS":
        from breakout import nonstop
        return nonstop.model_starts(cfg, now, nonstop.live_feed(client), report, book or load_book())
    fresh = (lambda t: t is not None and t <= now <= t + cfg.start_late_ms)
    out = []
    if cfg.kind == "A7":
        for row in journal.load_ladders(cfg.model, ("open",)):
            if row.kind == "grid" and fresh(row.start_ts) and (cfg.symbols is None or row.symbol in cfg.symbols):
                st = row.state
                out.append(ModelStart(f"L{row.id}", row.symbol, row.start_ts,
                                      row.start_ts + int(st.get("max_bars", 168)) * HOUR, atr_pct=st["atr_abs"] / st["p0"]))
        return sorted(out, key=lambda m: m.ref)
    if cfg.kind == "KP":
        from breakout import grid_kp
        return grid_kp.model_starts(cfg, now)
    from breakout import short_grid
    model = SHORT_GRIDS[cfg.model]
    for s in short_grid.load_state(model).sessions:
        if s.end is None and fresh(s.start) and (cfg.symbols is None or s.sym in cfg.symbols):
            out.append(ModelStart(f"K{s.sym}{s.start}", s.sym, s.start, s.start + model.days * 24 * HOUR,
                                  lo_h=s.lo_h, hi_h=s.hi_h))
    return out


def start_blocker(cfg: GridRealConfig, st: ModelStart, book: GridBook, positions: dict[str, LivePosition],
                  taken: set[str]) -> str | None:
    mine = [s for s in live(book) if s.model == cfg.model]
    if cfg.kind in ("AVG", "NS"):
        from breakout import grid_avg, nonstop
        why = (nonstop if cfg.kind == "NS" else grid_avg).start_blocker(cfg, st.symbol, len(mine))
        if why:
            return why
    if len(mine) >= cfg.max_sessions:
        return f"уже {len(mine)} сессий из {cfg.max_sessions}"
    busy = [*positions, *taken, *(sides.place(s.symbol, s.direction) for s in live(book))]
    if sides.rival(st.symbol, direction_of(cfg), busy):
        return "по активу уже есть позиция (одна позиция на актив)"
    return None


def direction_of(cfg: GridRealConfig) -> str:
    """Сторона сетки: K — шорт, нон-стоп — свою, остальные — лонг."""
    if cfg.kind == "NS":
        from breakout import nonstop
        return nonstop.model_cfg(cfg.model).side
    return "SHORT" if cfg.kind == "K" else "LONG"


def open_session(cfg: GridRealConfig, st: ModelStart, client: BybitClient, equity: float, heat_cash: float,
                 book: GridBook, gross_now: float = 0.0,
                 pool_check: Callable[[RealGrid, float], str | None] | None = None) -> tuple[RealGrid | None, str]:
    """Размер, допуск (G2; K+ — общий лимит risk_pool) и потолок номинала счёта → новая сессия (ещё без ордеров)
    или None и причина пропуска."""
    inst, price = client.instrument(st.symbol), client.last_price(st.symbol)
    if cfg.kind == "KP":
        from breakout import grid_kp
        s = grid_kp.size(cfg, st, inst, price, equity, book, _now_ms())
    elif cfg.kind == "AVG":
        from breakout import grid_avg
        s = grid_avg.size(cfg, st, inst, price, equity, book, _now_ms())
    elif cfg.kind == "NS":
        from breakout import nonstop
        s = nonstop.size(cfg, st, inst, price, equity, book, _now_ms())
    else:
        s = _sized_a7(cfg, st, inst, price, equity, book) if cfg.kind == "A7" else _sized_k(cfg, st, inst, price, equity, book)
    if isinstance(s, str):
        return None, s
    if cfg.kind == "KP":
        why = pool_check(s, equity) if pool_check else "нет общего лимита риска (risk_pool) — K+ не стартует"
        if why:
            return None, why
    held = sum(risk_cash(x) for x in holding(book))
    if cfg.kind not in ("KP", "AVG", "NS") and heat_cash + held + s.worst_cash > REAL_G2_MAX * equity:
        return None, (f"допуск G2: риск ног ${heat_cash:.2f} + сеток ${held:.2f} + новой ${s.worst_cash:.2f} > "
                      f"{100 * REAL_G2_MAX:.0f}% капитала ${equity:.2f}")
    if gross_now + s.notional > REAL_GROSS_MAX * equity:
        return None, (f"потолок номинала счёта: ${gross_now:.2f} + сетка ${s.notional:.2f} > {REAL_GROSS_MAX:g} × "
                      f"капитал ${equity:.2f}")
    book.next_id += 1
    book.sessions.append(s)
    return s, ""


def _sized_a7(cfg: GridRealConfig, st: ModelStart, inst: Instrument, price: float, equity: float,
              book: GridBook) -> RealGrid | str:
    w = a7_worst(st.atr_pct)
    deposit = equity * min(cfg.nav_cap, cfg.budget / w)
    atr = st.atr_pct * price
    base_usd = deposit * GRID_LEVERAGE / GRID_UNITS
    qty, note = sized_qty(inst, price, base_usd / price, cfg.round_up_max)
    if qty <= 0:
        return f"база ${base_usd:.2f}: {note}"
    k = qty * price / base_usd                                 # округление базы вверх растит всю сетку
    return RealGrid(book.next_id, "A7", cfg.model, st.ref, st.symbol, "LONG", _now_ms(), st.end_ts, price,
                    price - GRID_CORRIDOR_ATR * atr, price + GRID_CORRIDOR_ATR * atr, GRID_STEP_ATR * atr,
                    base_usd * k, w * deposit * k, notional=deposit * k * GRID_LEVERAGE,
                    note=f"ATR {st.atr_pct:.1%}, депозит ${deposit * k:.2f}" + (f"; {note}" if note else ""))


def _sized_k(cfg: GridRealConfig, st: ModelStart, inst: Instrument, price: float, equity: float,
             book: GridBook) -> RealGrid | str:
    from breakout.short_grid import worst
    w = worst(st.lo_h, st.hi_h, K_LEVERAGE) + K_LEVERAGE * FEE_PAD
    margin = equity * min(cfg.nav_cap, cfg.budget / w)
    lo, hi = price * (1 - st.lo_h), price * (1 + st.hi_h)
    step = (hi - lo) / K_CELLS
    q = margin * K_LEVERAGE / sum(lo + step * i for i in range(K_LEVELS))
    qty, note = sized_qty(inst, lo, q, cfg.round_up_max)       # нижний уровень — самый мелкий ордер в $
    if qty <= 0:
        return f"ячейка {q:.6g} × ${lo:.6g}: {note}"
    k = qty / q
    return RealGrid(book.next_id, "K", cfg.model, st.ref, st.symbol, "SHORT", _now_ms(), st.end_ts, price, lo, hi,
                    step, qty, margin * w * k, held=[lo + step * c < price for c in range(K_CELLS)],
                    notional=qty * sum(lo + step * i for i in range(K_LEVELS)),
                    note=f"коридор −{100 * st.lo_h:.0f}% / +{100 * st.hi_h:.0f}%, маржа ${margin * k:.2f}"
                         + (f"; {note}" if note else ""))


# ───────────────────────── исполнения ─────────────────────────

def ingest(s: RealGrid, client: BybitClient) -> bool:
    """Новые исполнения → объёмы ордеров сессии (K: ячейки переворачиваются по полному исполнению). → True, если
    позицию закрыл не наш ордер (сработал стоп позиции на бирже)."""
    stopped, seen = False, set(s.exec_seen)
    by_link = s.orders
    for e in client.executions(s.symbol, max(s.exec_ts, s.start_ts)):
        if e.exec_id in seen:
            continue
        seen.add(e.exec_id)
        s.exec_seen.append(e.exec_id)
        s.exec_ts = max(s.exec_ts, e.ts)
        if e.link_id.startswith(prefix(s)) and not s.opened_ts:
            s.opened_ts = e.ts
        spec = by_link.get(e.link_id) or adopt_orphan(s, e)
        if spec is not None:
            was = spec.filled
            spec.filled += e.qty
            if s.kind == "K" and was < FILLED * spec.qty <= spec.filled:
                s.held[int(spec.tag[1:-1])] = spec.side == "Sell"
        elif not e.link_id.startswith(prefix(s)) and e.side == s.close_side and s.opened_ts and e.ts >= s.opened_ts and not other_side(e):
            stopped = True
    s.exec_seen = s.exec_seen[-300:]
    return stopped


OTHERS = re.compile(r"^(BO\d+E|G\d+-(d\d+(b|s\d+)|open|c\d+s))")       # входы других модулей и сеток


def other_side(e) -> bool:
    """Исполнение той же стороны, что наш выход, но открыло другую сторону монеты (sides): нашей позиции оно не касается."""
    return e.opens or sides.used() and OTHERS.match(e.link_id) is not None


ORPHAN = re.compile(r"^G\d+-(d\d+s\d+|d\d+tp|c\d+[bs])n\d+$")


def adopt_orphan(s: RealGrid, e) -> OrderSpec | None:
    """Исполнение ордера сессии, которого нет в состоянии (сбой между отправкой и записью): восстановить запись по
    метке из orderLinkId, чтобы исполненный объём учёлся (аудит Qwen 25.11: иначе уровень выставился бы заново на
    полный объём поверх купленного)."""
    m = ORPHAN.match(e.link_id) if e.link_id.startswith(prefix(s)) else None
    if m is None:
        return None
    tag = m.group(1)
    qty = s.unit if s.kind == "K" else e.qty                  # A7: остаток уровня считается от исполненного
    spec = OrderSpec(tag, e.side, e.price, qty, tag.endswith(("tp", "b")) if s.kind == "K" else tag.endswith("tp"))
    s.orders[e.link_id] = spec
    return spec


def prefix(s: RealGrid) -> str:
    """Начало orderLinkId ордеров сессии (разделитель: у сессии 1 не должно совпасть с 10)."""
    return f"G{s.id}-"


def add_pnl(s: RealGrid, client: BybitClient) -> None:
    if not s.opened_ts:
        return
    since = max(s.pnl_ts, s.opened_ts)
    fact = client.closed_since(s.symbol, since, s.direction)
    if fact is not None and fact.last_ts >= since:
        s.pnl += fact.pnl
        s.pnl_ts = fact.last_ts + 1


# ───────────────────────── шаг сессии ─────────────────────────

def here_of(s: RealGrid, client: BybitClient) -> LivePosition | None:
    """Позиция этой сетки на бирже сейчас."""
    return sides.find(client.positions(), s.symbol, s.direction)


def step(s: RealGrid, client: BybitClient, report: "RealReport",
         blocked: Callable[[str], str | None] = lambda _: None) -> None:
    """blocked — запрещены ли сейчас входы модуля; спрашивает только NS: он открывает сделки и внутри сессии."""
    if s.status == "closing":
        finish(s, client, s.reason or "повтор закрытия", report)
        return
    if s.status == "settling":
        settle(s, client, report)
        return
    stopped = ingest(s, client)
    add_pnl(s, client)
    price = client.last_price(s.symbol)
    reason = exit_reason(s, price, stopped)
    if reason:
        finish(s, client, reason, report)
        return
    here = here_of(s, client)
    if here is not None and here.direction != s.direction:
        report.alerts.append(f"🚨 сетка {s.symbol}: на бирже {here.direction}, у сетки {s.direction} — сессия закрывается")
        finish(s, client, "чужое направление", report)
        return
    if s.kind == "NS":
        from breakout import nonstop
        here = nonstop.position(s, client, here, price, report, blocked, _now_ms(), nonstop.live_feed(client))
    else:
        here = start_position(s, client, here, price, report)
    if (here is None and s.kind in ("A7", "KP", "AVG", "NS")) or s.deal == 0 or s.status != "open":
        return
    if here is not None:
        if not keep_stop(s, client, here, report) or not check_size(s, here, client, report):
            return
    inst = client.instrument(s.symbol)
    if s.kind == "KP":
        from breakout import grid_kp
        want = grid_kp.want(s, here, inst)
        grid_kp.update_risk(s, here, want)          # до place: place забирает из want стоящие ордера
    elif s.kind == "AVG":
        from breakout import grid_avg
        want = grid_avg.want(s, here, inst, _now_ms())
    elif s.kind == "NS":
        want = nonstop.want(s, here, inst, _now_ms())
    else:
        want = want_a7(s, here, inst) if s.kind == "A7" else want_k(s)
    place(s, client, want)


def exit_reason(s: RealGrid, price: float, stopped: bool) -> str | None:
    if s.kind == "KP":
        from breakout import grid_kp
        return grid_kp.exit_reason(s, price, stopped, _now_ms())
    if s.kind == "AVG":
        from breakout import grid_avg
        return grid_avg.exit_reason(s, price, stopped)
    if s.kind == "NS":
        from breakout import nonstop
        return nonstop.exit_reason(s, price, stopped, _now_ms())
    if s.kind == "A7":
        return ("STOP" if stopped or price <= s.lo else "UP" if price >= s.hi
                else "TIME" if _now_ms() >= s.end_ts else None)
    return ("STOP" if stopped or price >= s.hi + s.step else "PROFIT" if price <= s.lo - s.step
            else "TIME" if _now_ms() >= s.end_ts else None)


def start_position(s: RealGrid, client: BybitClient, here: LivePosition | None, price: float,
                   report: "RealReport") -> LivePosition | None:
    """A7: позиции нет — новая сделка (первая или после тейка); K: начальный шорт один раз. → позиция после шага."""
    if s.kind == "K" and s.deal == 0:
        n, link = sum(s.held), f"{prefix(s)}open"
        if client.order_filled(s.symbol, link) is None:    # прошлый раз ордер не дошёл — отправить (тот же id)
            client.set_leverage(s.symbol, K_LEVERAGE)
            client.open_market(s.symbol, "SHORT", s.unit * n, s.stop_px, TRIGGER, link)
        s.deal = 1                                         # только после принятого ордера (аудит Qwen 25.11)
        report.lines.append(f"🔴 шорт-сетка {s.symbol}: старт {s.unit * n:g} @ ≈{price:.6g} ({n} ячеек), коридор "
                            f"{s.lo:.6g}–{s.hi:.6g}, стоп {s.stop_px:.6g}")
        return here_of(s, client)
    if s.kind == "K" or here is not None:
        if s.kind in ("A7", "KP", "AVG") and here is not None and s.first <= 0:
            s.first = here.avg_price
        return here
    if s.deal > 0 and s.kind == "AVG":
        from breakout import grid_avg
        gone = grid_avg.flat_reason(s, ingest(s, client))
        if gone:
            finish(s, client, gone, report)
        return None
    if s.deal > 0:
        gone = flat_reason(s)
        if gone:
            finish(s, client, gone, report)
            return None
        if s.kind == "KP" and not kp_ready(s, client, report):
            return None
        s.deals += 1
        cancel_mine(s, client)
    s.deal += 1
    s.first, s.next_ts = 0.0, 0
    inst = client.instrument(s.symbol)
    if s.kind == "KP":
        from breakout import grid_kp
        qty, stop = grid_kp.qty_of(inst, price, s.parts[0]), price * (1 - s.stop_frac)
    elif s.kind == "AVG":
        from breakout import grid_avg
        qty, stop = grid_avg.plan(grid_avg.model_cfg(s.model), inst, price)[0][1], price * (1 - s.stop_frac)
    else:
        qty, stop = sized_qty(inst, price, s.unit / price, GRID_REAL[s.model].round_up_max)[0], s.stop_px
    client.set_leverage(s.symbol, int(GRID_LEVERAGE))
    client.open_market(s.symbol, "LONG", qty, stop, TRIGGER, f"{prefix(s)}d{s.deal}b")
    here = here_of(s, client)
    if here is not None:
        s.first = here.avg_price
    report.lines.append(f"🟢 сетка {s.symbol}: сделка {s.deal}, база {qty:g} @ ≈{price:.6g}")
    return here


def kp_ready(s: RealGrid, client: BybitClient, report: "RealReport") -> bool:
    """K+ после тейка: заморожена — конец сессии; новая сделка — с часа, следующего за исполнением тейка."""
    from breakout import grid_kp
    if s.frozen:
        finish(s, client, "докупки отменены риск-менеджером — сессия завершена на тейке", report)
        return False
    s.next_ts = s.next_ts or grid_kp.next_deal_ts(s.exec_ts)
    if _now_ms() < s.next_ts:
        s.risk_filled, s.risk_next, s.notional = 0.0, s.parts[0] * s.stop_frac, s.parts[0]
        return False
    return True


def flat_reason(s: RealGrid) -> str | None:
    """A7, позиции нет после начатой сделки: тейк исполнен — None (новая сделка); иначе причина конца сессии."""
    if s.first <= 0:
        return "база сделки не исполнилась на бирже — сессия остановлена, проверь"
    tp = sum(o.filled for o in s.orders.values() if o.tag == f"d{s.deal}tp")
    return None if tp > 0 else "позиция закрыта не сеткой (вручную / биржей) — сессия остановлена"


def keep_stop(s: RealGrid, client: BybitClient, here: LivePosition, report: "RealReport") -> bool:
    """Стоп позиции на краю коридора: поставить и перечитать (как у ног); не встал или дальше нужного — закрыть сессию,
    ближе — принять. → False, если сессия закрывается (аудит Qwen 25.11)."""
    want = client.stop_price(s.symbol, s.direction, s.stop_px)
    tick = client.instrument(s.symbol).tick
    if here.stop is not None and abs(here.stop - want) <= tick / 2:
        return True
    client.set_stop(s.symbol, s.direction, s.stop_px, TRIGGER)
    got = here_of(s, client)
    if got is None:
        return False                                       # закрылась между вызовами — разберёт следующая сверка
    if got.stop is None:
        finish(s, client, "стоп позиции сетки не выставился", report)
        return False
    further = got.stop < want - tick / 2 if s.direction == "LONG" else got.stop > want + tick / 2
    if further:
        finish(s, client, f"стоп сетки на бирже {got.stop} дальше нужного {want:.6g}", report)
        return False
    return True


SIZE_BAD_MAX = 3                      # K: столько сверок подряд позиция ≠ ячейкам → сессия закрывается


def check_size(s: RealGrid, here: LivePosition, client: BybitClient, report: "RealReport") -> bool:
    """K: позиция биржи против ячеек сетки. Расхождение одну сверку — бывает (исполнение между чтениями); три подряд
    (частичное исполнение снятого ордера, ручная сделка) — сессия закрывается (аудит Qwen 25.11). → False, если закрыта."""
    if s.kind in ("KP", "AVG", "NS"):
        return kp_guard(s, here, client, report)
    if s.kind != "K":
        return True
    expect = s.unit * sum(s.held)
    if abs(here.size - expect) <= max(0.02 * expect, s.unit / 2):
        s.size_bad = 0
        return True
    s.size_bad += 1
    if s.size_bad < SIZE_BAD_MAX:
        return True
    report.alerts.append(f"🚨 шорт-сетка {s.symbol}: на бирже {here.size:g}, по ячейкам {expect:g} "
                         f"{SIZE_BAD_MAX} сверки подряд — сессия закрывается")
    finish(s, client, "объём позиции не сходится с ячейками", report)
    return False


def kp_guard(s: RealGrid, here: LivePosition, client: BybitClient, report: "RealReport") -> bool:
    """K+ (kpguard 17.12): позиция биржи больше плана сделки или уровень исполнен сверх объёма → тревога и заморозка
    (докупки снимаются, тейк и стоп остаются). Сессию не закрывает → True."""
    from breakout import grid_avg, grid_kp, nonstop
    if s.frozen or s.first <= 0:
        return True
    inst = client.instrument(s.symbol)
    module, name = {"AVG": (grid_avg, "бот усреднения"), "NS": (nonstop, "нон-стоп")}.get(s.kind, (grid_kp, "K+"))
    over = module.overfilled(s, here, inst)
    if over:
        s.frozen = True
        report.alerts.append(f"🚨 {name} {s.symbol}: {over} — докупки сняты (заморозка), тейк и стоп остаются; проверь позицию")
    return True


def want_a7(s: RealGrid, here: LivePosition | None, inst: Instrument) -> dict[str, OrderSpec]:
    """Нужные лимитки A7: недобранные страховочные текущей сделки и тейк на всю позицию."""
    if here is None or s.first <= 0:
        return {}
    want: dict[str, OrderSpec] = {}
    for k in range(1, GRID_ORDERS + 1):
        level = s.first - s.step * k
        if level <= s.lo:
            break
        tag = f"d{s.deal}s{k}"
        target = s.unit * GRID_MULT ** k / level
        left = target - sum(o.filled for o in s.orders.values() if o.tag == tag)
        qty, _ = sized_qty(inst, level, left, 1.0)
        if left > (1 - FILLED) * target and qty > 0:
            want[tag] = OrderSpec(tag, "Buy", level, qty, False)
    tp = f"d{s.deal}tp"
    want[tp] = OrderSpec(tp, "Sell", here.avg_price + GRID_TP_ATR / GRID_STEP_ATR * s.step, here.size, True)
    return want


def want_k(s: RealGrid) -> dict[str, OrderSpec]:
    """Нужные лимитки K: открытая ячейка — покупка на нижнем уровне, закрытая — продажа на верхнем (кроме верхней)."""
    want: dict[str, OrderSpec] = {}
    for c, held in enumerate(s.held):
        if held:
            want[f"c{c}b"] = OrderSpec(f"c{c}b", "Buy", s.level(c), s.unit, True)
        elif c < K_CELLS - 1:
            want[f"c{c}s"] = OrderSpec(f"c{c}s", "Sell", s.level(c + 1), s.unit, False)
    return want


def same(a: OrderSpec, b: OrderSpec, inst: Instrument) -> bool:
    """Стоящий ордер годится: та же цена; у тейка A7 — и тот же объём (позиция выросла — тейк заново)."""
    if abs(a.price - b.price) > inst.tick / 2:
        return False
    return not a.tag.endswith("tp") or abs(a.qty - b.qty) <= inst.qty_step / 2


def place(s: RealGrid, client: BybitClient, want: dict[str, OrderSpec]) -> None:
    """Сверка ордеров: стоящий нужный — оставить; лишний / устаревший — снять; недостающий — поставить."""
    inst, resting = client.instrument(s.symbol), client.open_orders(s.symbol)
    for link in resting:                     # ордер сессии, которого нет в состоянии (сбой после отправки) — снять
        if link.startswith(prefix(s)) and link not in s.orders:
            client.cancel_order(s.symbol, link)
    for link, spec in list(s.orders.items()):
        if link not in resting:
            continue
        need = want.get(spec.tag)
        if need is not None and same(spec, need, inst):
            want.pop(spec.tag)
        else:
            client.cancel_order(s.symbol, link)
    prune(s, resting)
    wait_exec(s, resting, want)
    for tag, spec in want.items():
        s.seq += 1
        link = f"{prefix(s)}{tag}n{s.seq}"
        s.orders[link] = spec                # сначала в состояние: сбой после отправки не потеряет ордер
        client.place_limit(s.symbol, spec.side, spec.qty, spec.price, link, spec.reduce, s.stop_px, TRIGGER)


KP_EXEC_WAIT_MS = 120_000                 # kpdup 21.12: ждать исполнение исчезнувшей докупки до повтора уровня


def wait_exec(s: RealGrid, resting: dict, want: dict[str, OrderSpec]) -> None:
    """K+: докупка уровня, чей прошлый ордер исчез со стакана без пришедшего исполнения, — не ставить 2 минуты (FF 19.12)."""
    if s.kind not in ("KP", "AVG", "NS"):
        return
    now = _now_ms()
    for tag in [t for t, w in want.items() if not w.reduce]:
        gone = [o for link, o in s.orders.items() if o.tag == tag and link not in resting and o.filled < FILLED * o.qty]
        for o in gone:
            o.gone_ts = o.gone_ts or now
        if gone and now - min(o.gone_ts for o in gone) < KP_EXEC_WAIT_MS:
            want.pop(tag)


def cancel_mine(s: RealGrid, client: BybitClient) -> None:
    """Снять только ордера этой сессии (ручные ордера владельца по символу не трогаем; аудит Qwen 25.11)."""
    for link in client.open_orders(s.symbol):
        if link.startswith(prefix(s)):
            client.cancel_order(s.symbol, link)


def tag_deal(tag: str) -> int:
    """Номер сделки A7 из метки d<сделка>s<уровень> / d<сделка>tp."""
    return int(tag[1:].split("s")[0].split("t")[0])


def prune(s: RealGrid, resting: dict) -> None:
    """Убрать из состояния ордера, по которым исполнений больше не будет: исполненные полностью и не стоящие; у A7 —
    ордера сделок старше предыдущей (их исполнения уже пришли). Остальные держим — поздние исполнения не потеряются."""
    for link, o in list(s.orders.items()):
        if link in resting:
            continue
        if s.kind in ("KP", "AVG", "NS"):     # kpfix 16.12: уровни текущей сделки держим — по ним want() видит купленное
            if tag_deal(o.tag) < s.deal:
                s.orders.pop(link)
            continue
        stale = s.kind == "A7" and tag_deal(o.tag) < s.deal - 1
        if o.filled >= FILLED * o.qty or stale:
            s.orders.pop(link)


def finish(s: RealGrid, client: BybitClient, reason: str, report: "RealReport") -> None:
    """Конец сессии: снять ордера, закрыть позицию по рынку; не закрылось — «closing», повтор на следующей сверке."""
    s.status, s.reason = "closing", reason
    ingest(s, client)
    cancel_mine(s, client)
    here = here_of(s, client)
    if here is not None and here.direction == s.direction:
        s.seq += 1
        client.close_market(s.symbol, s.direction, here.size, f"{prefix(s)}x{s.seq}")
        if here_of(s, client) is not None:
            report.alerts.append(f"сетка {s.symbol}: закрытие ({reason}) отправлено, позиция ещё есть — повтор")
            return
    s.status, s.close_ts = "settling", _now_ms()
    if s.kind in ("AVG", "NS"):
        from breakout import grid_avg, nonstop
        (nonstop if s.kind == "NS" else grid_avg).after_end(s, reason, report)
    settle(s, client, report)


def settle(s: RealGrid, client: BybitClient, report: "RealReport") -> None:
    """Позиции нет — ждать closed-pnl закрытия (≤ SETTLE_MS), затем «closed» и итог (аудит Qwen 25.11: запись
    закрытия у Bybit появляется с задержкой — итог был бы занижен)."""
    add_pnl(s, client)
    flat = s.kind == "NS" and not s.deal_ts                    # место стояло без позиции — записи закрытия не будет
    if not flat and s.pnl_ts <= s.close_ts - 60_000 and _now_ms() - s.close_ts < SETTLE_MS:
        return
    s.status = "closed"
    mark = "✅" if s.pnl > 0 else "❌" if s.pnl < 0 else "⚪"
    what = {"A7": "сетка", "K": "шорт-сетка", "AVG": "сделка бота усреднения", "NS": "неделя нон-стопа"}.get(s.kind, "сетка K+")
    report.lines.append(f"{mark} {what} {s.symbol} закрыта ({s.reason}) | ${s.pnl:+.2f} по бирже"
                        + (f" | тейков {s.deals}" if s.kind not in ("K", "AVG") else ""))


# ───────────────────────── проход ─────────────────────────

def sync(client: BybitClient, blocked: Callable[[str], str | None], heat_cash: Callable[[float], float],
         taken: set[str], report: "RealReport", gross_now: Callable[[], float] = lambda: 0.0,
         pool_check: Callable[[RealGrid, float], str | None] | None = None,
         over_hard: Callable[[], bool] | None = None) -> None:
    """REAL-сверка сеток: шаг живых сессий; риск счёта сверх потолка — заморозка докупок K+ (322); новые сессии
    моделей — если REAL сетки включён и входы не запрещены."""
    book = load_book()
    for s in live(book):
        try:
            step(s, client, report, blocked)
        except Exception as e:
            report.alerts.append(f"сетка {s.symbol}: сбой — {str(e)[:200]}; повтор при следующей сверке")
        save_book(book)
    if over_hard is not None and any(s.kind == "KP" for s in holding(book)):
        from breakout import grid_kp
        try:
            while over_hard() and (x := grid_kp.weakest(holding(book))) is not None:
                grid_kp.freeze(x, client, report)
                save_book(book)
        except Exception as e:
            report.alerts.append(f"сетки K+: проверка потолка риска — сбой {str(e)[:150]}")
    for cfg in GRID_REAL.values():
        if not enabled(cfg.model) or blocked(cfg.model):
            continue
        try:
            starts = model_starts(cfg, _now_ms(), client, report, book)
        except Exception as e:
            report.alerts.append(f"REAL-сетка {cfg.kind}: сессии модели не прочитаны — {str(e)[:150]}")
            continue
        for st in starts:
            if st.ref in book.seen:
                continue
            try:
                begin(cfg, st, client, heat_cash, taken, book, report, gross_now, pool_check)
            except Exception as e:
                report.alerts.append(f"REAL-сетка {cfg.kind} {st.symbol}: старт — сбой {str(e)[:150]}")
    book.seen = book.seen[-SEEN_KEEP:]
    book.skips = dict(list(book.skips.items())[-SEEN_KEEP:])
    save_book(book)


def begin(cfg: GridRealConfig, st: ModelStart, client: BybitClient, heat_cash: Callable[[float], float],
          taken: set[str], book: GridBook, report: "RealReport", gross_now: Callable[[], float] = lambda: 0.0,
          pool_check: Callable[[RealGrid, float], str | None] | None = None) -> None:
    book.seen.append(st.ref)
    positions = client.positions()
    why = start_blocker(cfg, st, book, positions, taken) or sides.prepare(client, st.symbol, direction_of(cfg), [*taken, *busy_places()])
    if why is None:
        equity = client.equity()
        s, why = open_session(cfg, st, client, equity, heat_cash(equity), book, gross_now(), pool_check)
        if s is not None:
            save_book(book)
            report.lines.append(f"🧱 REAL-сетка {cfg.kind} {st.symbol}: {s.note}; худший случай ${s.worst_cash:.2f}")
            try:
                step(s, client, report)
            except Exception as e:
                report.alerts.append(f"сетка {s.symbol}: сбой старта — {str(e)[:200]}; повтор при следующей сверке")
            return
    book.skips[st.ref] = why[:200]
    report.lines.append(f"⚪ REAL-сетка {cfg.kind} {st.symbol}: пропуск — {why}")


def close_all(client: BybitClient, report: "RealReport", reason: str) -> None:
    """Автостоп / «закрыть все»: все живые сетки — снять ордера и закрыть позиции."""
    book = load_book()
    for s in holding(book):
        try:
            finish(s, client, reason, report)
        except Exception as e:
            report.alerts.append(f"сетка {s.symbol}: закрытие — сбой {str(e)[:150]}; повтор")
        save_book(book)


def where(s: RealGrid) -> str:
    if s.kind == "AVG":
        from breakout import grid_avg
        return grid_avg.where(s, _now_ms())
    if s.kind == "NS":
        from breakout import nonstop
        return nonstop.where(s, _now_ms())
    if s.kind == "KP":
        return (f"сделка {s.deal}, стоп {s.stop_px:.6g}, риск ${risk_cash(s):.2f}"
                + (", докупки отменены" if s.frozen else ""))
    return f"коридор {s.lo:.6g}–{s.hi:.6g}"


def shown(model: str) -> bool:
    """Сетка торгует на деньги: включена или ещё ведёт открытую сессию."""
    return enabled(model) or any(s.model == model for s in live(load_book()))


def status_lines(only_shown: bool = False) -> list[str]:
    book = load_book()
    out = []
    for cfg in GRID_REAL.values():
        mine = [s for s in live(book) if s.model == cfg.model]
        if only_shown and not mine and not enabled(cfg.model):
            continue
        done = [s.pnl for s in book.sessions if s.model == cfg.model and s.status == "closed"]
        out.append(f"  {cfg.model} (сетка {cfg.kind}): {'🟢 вкл' if enabled(cfg.model) else '⏸ выкл'} | сессий "
                   f"{len(mine)}/{cfg.max_sessions} | закрыто {len(done)}" + (f", итог ${sum(done):+.2f}" if done else ""))
        out += [f"    {s.symbol} с {time.strftime('%d.%m %H:%M', time.gmtime(s.start_ts / 1000))} UTC | " + where(s) + f" | худший ${s.worst_cash:.2f} | по бирже ${s.pnl:+.2f}"
                + (f" | {s.status}" if s.status != "open" else "") for s in mine]
        if cfg.kind == "AVG":
            from breakout import grid_avg
            out += grid_avg.state_lines()
        if cfg.kind == "NS":
            from breakout import nonstop
            out += nonstop.state_lines(cfg.model)
    return out
