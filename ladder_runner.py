"""
Цикл модулей с докупками (config.LADDERS) — DRY, бумага: бот усреднения N40bull (kind="dca") и сетка A7 при
глубоком / мелком откате BTC (kind="grid", состояние — LadderConfig.btc_state). Правила — breakout/ladder.py; здесь данные, журнал и уведомления.

Один проход (каждые LADDER_EVERY_MIN минут, в потоке BREAKOUT):
  dca: все часы после курсора по последний закрытый — старт ожидающих ботов по open часа, шаг открытых (докупки, стоп,
       тейк), решение на закрытии часа (свободный слот, BTC D1 BULL накануне → монета топ-100 с наибольшим ростом за
       480 часов); бот, выбранный на последнем часе, стартует сразу по open формирующегося часа;
  grid: открытые сессии — по закрытым часам; раз в сутки после закрытия дня BTC — сигналы дня (BTC в btc_state модуля),
       старт по open 00:00 UTC следующего дня (позже — с догоном закрытых часов: правила от времени запуска не зависят);
  фандинг: по отметкам часов удержания (ladder.add_mark) по мере публикации ставок; закрытая сделка с ещё не
       опубликованной ставкой — статус settling, доплата в баланс при следующих проходах.
Обработка идемпотентна: часы ≤ last_bar_ts строки и ≤ курсора модуля повторно не применяются. При первом запуске —
только решение на последнем закрытом часе (dca) / курсор дня без сигналов (grid), без истории задним числом.
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone

from breakout import journal
from breakout.config import DEPTH_MULTS, EMA_FAST, EMA_SLOW, LadderConfig
from breakout.indicators import Bar, atr_sma, btc_state, depth_mult, ema, market_regimes, move_7d
from breakout.ladder import (
    DAY, DCA_UNITS, HOUR, REASON_RU, LadderRow, dca_open, dca_step, dump_state, grid_open,
    grid_signal, grid_step, load_dca, load_grid, momentum, rank_by_momentum, settle_marks,
)
from breakout.universe import CapUniverse, Klines, bybit_klines, liquid_enough

SendFn = Callable[[int, str], None]
LADDER_EVERY_MIN = 5
FUNDING_EXPIRE_MS = 6 * HOUR          # отметка без расчёта старше — в этот час расчёта не было
MAX_CATCHUP_HOURS = 24 * 14           # догон после простоя (1000 часовых свечей: 480 на рост + запас)
CURSOR = "*"                          # курсор модуля в signal_cursor: dca — последний решённый час, grid — день сигналов


@dataclass
class LadderDeps:
    """Источники данных цикла — параметром (в тестах подменяются)."""
    hourly: Callable[[str], Klines]
    daily: Callable[[str], Klines]
    funding: Callable[[str, int, int], dict[int, float]]
    cap: CapUniverse
    now_ms: Callable[[], int]

    @classmethod
    def live(cls, cap: CapUniverse) -> "LadderDeps":
        import time

        from breakout.data import funding_history

        def funding(sym: str, a: int, b: int) -> dict[int, float]:
            f = funding_history(sym, a, b)
            return {t - t % HOUR: r for t, r in zip(f.ts, f.rate)}

        return cls(lambda s: bybit_klines(s, "60", HOUR), lambda s: bybit_klines(s, "D", DAY), funding, cap,
                   lambda: int(time.time() * 1000))


@dataclass
class LadderReport:
    opened: list[LadderRow] = field(default_factory=list)
    closed: list[LadderRow] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    regime: str | None = None


class BarBook:
    """Свечи на один проход: загрузка по требованию, поиск бара по времени; сбой — в ошибки, монета пропускается."""

    def __init__(self, load: Callable[[str], Klines], errors: list[str]) -> None:
        self._load = load
        self._errors = errors
        self._data: dict[str, tuple[Klines, dict[int, int]] | None] = {}

    def klines(self, sym: str) -> Klines | None:
        if sym not in self._data:
            try:
                k = self._load(sym)
                self._data[sym] = (k, {b.t: i for i, b in enumerate(k.closed)})
            except Exception as e:
                self._errors.append(f"{sym}: {str(e)[:120]}")
                self._data[sym] = None
        hit = self._data[sym]
        return hit[0] if hit else None

    def index(self, sym: str, t: int) -> int | None:
        if self.klines(sym) is None:
            return None
        return self._data[sym][1].get(t)

    def closed_between(self, sym: str, after: int, until: int) -> list[Bar]:
        """Закрытые бары с началом в (after, until]."""
        k = self.klines(sym)
        return [] if k is None else [b for b in k.closed if after < b.t <= until]

    def bar(self, sym: str, t: int) -> Bar | None:
        """Закрытый бар с началом t или формирующийся, если это он."""
        k = self.klines(sym)
        if k is None:
            return None
        i = self._data[sym][1].get(t)
        if i is not None:
            return k.closed[i]
        return k.forming if k.forming is not None and k.forming.t == t else None


def _day(ts: int) -> str:
    return datetime.fromtimestamp(ts / 1000, tz=timezone.utc).date().isoformat()


def _fmt_ts(ts: int | None) -> str:
    return "—" if ts is None else datetime.fromtimestamp(ts / 1000, tz=timezone.utc).strftime("%d.%m %H:%M")


def _settle_now(sym: str, marks: dict[int, float], deps: LadderDeps, report: LadderReport) -> float:
    """Фандинг по уже опубликованным ставкам перед закрытием (итог как в исследовании); сбой — досчёт позже."""
    if not marks:
        return 0.0
    now = deps.now_ms()
    try:
        rates = deps.funding(sym, min(marks) - 1, now)
    except Exception as e:
        report.errors.append(f"{sym}: фандинг не загружен ({str(e)[:80]})")
        return 0.0
    return settle_marks(marks, rates, now - FUNDING_EXPIRE_MS)


def _close_row(row: LadderRow, pnl: float, reason: str, end_ts: int, fills: int, marks: dict[int, float],
               report: LadderReport) -> None:
    row.status = "settling" if marks else "closed"
    row.pnl_usd, row.reason, row.end_ts, row.fills = pnl, reason, end_ts, fills
    journal.close_ladder(row, pnl)
    report.closed.append(row)


# ───────────────────────── бот усреднения ─────────────────────────

def _dca_hour(cfg: LadderConfig, row: LadderRow, bar: Bar, deps: LadderDeps, report: LadderReport) -> bool:
    """Старт (ожидающий бот) и шаг цикла на закрытом часе bar. True — цикл закрыт."""
    if row.status == "pending":
        cyc, marks = dca_open(bar.o, bar.t, row.deposit / DCA_UNITS), {}
        row.status, row.start_ts = "open", bar.t
        report.opened.append(row)
    else:
        cyc, marks = load_dca(row.state)
    ex = dca_step(cyc, bar, marks)
    row.last_bar_ts = bar.t
    row.fills = cyc.filled
    row.state = dump_state(cyc, marks)
    if ex is None:
        journal.save_ladder(row)
        return False
    cyc.funding += _settle_now(row.symbol, marks, deps, report)
    row.state = dump_state(cyc, marks)
    _close_row(row, cyc.close_pnl(ex), ex.reason, bar.t, cyc.filled, marks, report)
    if ex.reason == "STOP":
        journal.ban_ladder_symbol(cfg.name, row.symbol, bar.t)
    return True


def _dca_decide(cfg: LadderConfig, t: int, rows: dict[str, LadderRow], banned: set[str], book: BarBook,
                deps: LadderDeps, regimes: dict[str, str]) -> None:
    """Решение на закрытии часа t: свободные слоты при BTC D1 BULL накануне — монетам топ-N с наибольшим ростом."""
    free = cfg.slots - len(rows)
    btc_yesterday = regimes.get(_day(t - DAY))
    if free <= 0 or btc_yesterday != "BULL":
        return
    members = deps.cap.top(_day(t), cfg.top_n)
    moms: dict[str, float] = {}
    for sym in sorted(members):
        if sym in rows or sym in banned:
            continue
        k = book.index(sym, t)
        m = momentum(book.klines(sym).closed, k) if k is not None else None
        if m is not None:
            moms[sym] = m
    balance = journal.get_state(cfg.name).balance
    for sym in rank_by_momentum(moms, free):
        row = LadderRow(cfg.name, sym, "dca", "pending", t, cfg.slot_share * balance, rank=members[sym],
                        btc_state=btc_yesterday, note=f"рост за 20 дней {moms[sym]:+.1%}")
        journal.save_ladder(row)
        rows[sym] = row


def _dca_start_now(row: LadderRow, book: BarBook, last_closed: int, report: LadderReport) -> None:
    """Бот, выбранный на последнем закрытом часе, — старт по open формирующегося часа (его шаг — когда час закроется)."""
    bar = book.bar(row.symbol, last_closed + HOUR)
    if row.status != "pending" or row.signal_ts != last_closed or bar is None:
        return
    cyc = dca_open(bar.o, bar.t, row.deposit / DCA_UNITS)
    row.status, row.start_ts, row.last_bar_ts = "open", bar.t, bar.t - HOUR
    row.fills, row.state = 0, dump_state(cyc, {})
    journal.save_ladder(row)
    report.opened.append(row)


def _dca_advance(cfg: LadderConfig, row: LadderRow, book: BarBook, t: int, deps: LadderDeps,
                 report: LadderReport) -> bool:
    """Все закрытые часы строки по t включительно, ещё не применённые (ожидающий бот — после часа решения; пропуск
    свечи в данных Bybit догоняется в следующий проход). True — цикл закрыт."""
    after = row.signal_ts if row.status == "pending" else row.last_bar_ts
    for bar in book.closed_between(row.symbol, after, t):
        if _dca_hour(cfg, row, bar, deps, report):
            return True
    return False


def run_dca(cfg: LadderConfig, deps: LadderDeps) -> LadderReport:
    report = LadderReport()
    last_closed = deps.now_ms() // HOUR * HOUR - HOUR
    btc = deps.daily("BTC").closed
    regimes = market_regimes(btc, EMA_FAST, EMA_SLOW)
    report.regime = f"BTC {regimes[max(regimes)]}" if regimes else None
    cursor = journal.get_cursor(cfg.name, CURSOR)
    if cursor is None or cursor < last_closed:
        first = last_closed if cursor is None else max(cursor + HOUR, last_closed - MAX_CATCHUP_HOURS * HOUR)
        if cursor is not None and cursor + HOUR < first:
            report.errors.append(f"простой {(first - cursor) // HOUR} ч — догон только за {MAX_CATCHUP_HOURS} ч")
        book = BarBook(deps.hourly, report.errors)
        rows = {r.symbol: r for r in journal.load_ladders(cfg.name, ("pending", "open"))}
        banned = journal.ladder_banned(cfg.name)
        for t in range(first, last_closed + HOUR, HOUR):
            for sym, row in list(rows.items()):
                if _dca_advance(cfg, row, book, t, deps, report):
                    del rows[sym]
                    banned = journal.ladder_banned(cfg.name)
            _dca_decide(cfg, t, rows, banned, book, deps, regimes)
            journal.set_cursor(cfg.name, CURSOR, t)
        for row in list(rows.values()):
            _dca_start_now(row, book, last_closed, report)
    report.errors.extend(deps.cap.warnings)
    deps.cap.warnings.clear()
    settle_funding(cfg, deps, report)
    return report


# ───────────────────────── сетка ─────────────────────────

def _grid_advance(row: LadderRow, book: BarBook, until: int, deps: LadderDeps,
                  report: LadderReport) -> LadderRow | None:
    """Закрытые часы сессии после last_bar_ts по until включительно. → открытая сессия монеты после шага (та же,
    повторная после стопа — 149 C) или None."""
    k = book.klines(row.symbol)
    if k is None:
        return row
    s, marks = load_grid(row.state)
    for bar in k.closed:
        if bar.t <= (row.last_bar_ts if row.last_bar_ts is not None else -1) or bar.t > until:
            continue
        out = grid_step(s, bar, marks)
        row.last_bar_ts = bar.t
        if out is not None:
            s.funding += _settle_now(row.symbol, marks, deps, report)
            row.state = dump_state(s, marks)
            _close_row(row, s.net, out, bar.t, s.deals, marks, report)
            if out == "STOP" and s.regrid_left > 0:
                return _grid_advance(_regrid(row, s, bar, report), book, until, deps, report)
            return None
    row.fills, row.state = s.deals, dump_state(s, marks)
    journal.save_ladder(row)
    return row


def _regrid(row: LadderRow, s, bar: Bar, report: LadderReport) -> LadderRow:
    """149 C: после стопа — новая сессия с цены стопа (close часа стопа), тот же ATR% и депозит, без следующего повтора."""
    start = bar.t + HOUR
    new = grid_open(bar.c, s.atr_abs / s.p0, row.deposit, start, s.corridor_atr, s.max_bars, s.regrid_left - 1)
    nrow = LadderRow(row.module, row.symbol, "grid", "open", row.signal_ts, row.deposit, start_ts=start,
                     last_bar_ts=bar.t, state=dump_state(new, {}), fills=0, rank=row.rank, btc_state=row.btc_state,
                     note=f"повторная сетка после стопа {_fmt_ts(bar.t)}")
    journal.save_ladder(nrow)
    report.opened.append(nrow)
    return nrow


def grid_candidate(d1: Klines, day: str) -> tuple[float, float] | None:
    """Сигнал RANGE7 на закрытии дня day → (ATR% , отход от EMA20 в ATR) или None (фильтр панели раунда 36 внутри)."""
    i = next((k for k in range(len(d1.closed) - 1, -1, -1) if d1.closed[k].day == day), None)
    if i is None or not liquid_enough(d1.turnover, i):
        return None
    bars = d1.closed[:i + 1]
    a = atr_sma(bars, 14)[i]
    e20 = ema([b.c for b in bars], 20)[i]
    if a is None or a <= 0 or e20 is None:
        return None
    atr_pct, ext20 = a / bars[i].c, (bars[i].c - e20) / a
    return (atr_pct, ext20) if grid_signal(atr_pct, ext20) else None


def session_deposit(cfg: LadderConfig, balance: float, d1: Klines, day: str) -> tuple[float, str]:
    """Депозит сессии сетки: доля баланса × множитель глубины падения (180, если задан) → (депозит, метка для note)."""
    if cfg.depth_cuts is None:
        return cfg.slot_share * balance, ""
    move = move_7d(d1.closed, day)
    mult = depth_mult(move, cfg.depth_cuts, DEPTH_MULTS)
    shown = "нет данных" if move is None else f"{move:+.1%}"
    return cfg.slot_share * balance * mult, f", ход 7 дн. {shown}, размер ×{mult:g}"


def grid_members(cfg: LadderConfig, day: str, deps: LadderDeps) -> dict[str, int]:
    """Вселенная сетки на день: топ-N по капитализации или свой список (137: мажоры; место — для порядка слотов,
    вне снимка — в конец)."""
    if cfg.symbols is None:
        return {sym: rank for sym, rank in deps.cap.top(day, cfg.top_n).items() if sym not in cfg.exclude}
    ranks = deps.cap.top(day, 1000)
    return {sym: ranks.get(sym, 1000 + k) for k, sym in enumerate(cfg.symbols)}


def _grid_signals(cfg: LadderConfig, day_bar: Bar, state: str | None, rows: dict[str, LadderRow], book: BarBook,
                  deps: LadderDeps, last_closed: int, report: LadderReport) -> None:
    """Сигналы дня day_bar при BTC в состоянии модуля (cfg.btc_state): слоты по месту в топе, старт с open 00:00
    следующего дня."""
    if cfg.btc_state is not None and state != cfg.btc_state:
        return
    members = grid_members(cfg, day_bar.day, deps)
    found: list[tuple[int, str, float, float]] = []
    hits = 0                                     # сигналов вселенной в этот день, вместе с монетами в сессии (137)
    for sym in sorted(members):
        try:
            hit = grid_candidate(deps.daily(sym), day_bar.day)
        except Exception as e:
            report.errors.append(f"{sym}: {str(e)[:120]}")
            continue
        hits += hit is not None
        if hit is not None and sym not in rows:
            found.append((members[sym], sym, *hit))
    start = day_bar.t + DAY
    for rank, sym, atr_pct, ext20 in sorted(found)[:max(0, cfg.slots - len(rows))]:
        bar = book.bar(sym, start)
        if bar is None:
            report.errors.append(f"{sym}: нет часовой свечи старта {_fmt_ts(start)} — сессии нет")
            continue
        deposit, depth_note = session_deposit(cfg, journal.get_state(cfg.name).balance, deps.daily(sym), day_bar.day)
        s = grid_open(bar.o, atr_pct, deposit, start, cfg.grid_corridor_atr, cfg.grid_bars, int(cfg.grid_regrid))
        row = LadderRow(cfg.name, sym, "grid", "open", day_bar.t, deposit, start_ts=start, last_bar_ts=start - HOUR,
                        state=dump_state(s, {}), fills=0, rank=rank, btc_state=state,
                        note=f"ATR {atr_pct:.1%}, close от EMA20 {ext20:+.2f} ATR"
                             + (f", сигналов вселенной в день {hits}" if cfg.symbols else "") + depth_note)
        journal.save_ladder(row)
        report.opened.append(row)
        cur = _grid_advance(row, book, last_closed, deps, report)
        if cur is None:
            rows.pop(sym, None)
        else:
            rows[sym] = cur


def run_grid(cfg: LadderConfig, deps: LadderDeps) -> LadderReport:
    report = LadderReport()
    last_closed = deps.now_ms() // HOUR * HOUR - HOUR
    btc = deps.daily("BTC").closed
    if len(btc) < EMA_SLOW + 50:
        raise RuntimeError(f"мало истории BTC для режима ({len(btc)} баров)")
    closes = [b.c for b in btc]
    e50, e200 = ema(closes, EMA_FAST), ema(closes, EMA_SLOW)
    state = btc_state(btc[-1].c, e50[-1], e200[-1])
    report.regime = f"BTC {state}"
    book = BarBook(deps.hourly, report.errors)
    rows = {r.symbol: r for r in journal.load_ladders(cfg.name, ("open",))}
    for sym, row in list(rows.items()):
        cur = _grid_advance(row, book, last_closed, deps, report)
        if cur is None:
            del rows[sym]
        else:
            rows[sym] = cur
    cursor = journal.get_cursor(cfg.name, CURSOR)
    if cursor is not None and cursor < btc[-1].t:
        _grid_signals(cfg, btc[-1], state, rows, book, deps, last_closed, report)
    journal.set_cursor(cfg.name, CURSOR, btc[-1].t)
    report.errors.extend(deps.cap.warnings)
    deps.cap.warnings.clear()
    settle_funding(cfg, deps, report)
    return report


# ───────────────────────── фандинг, расписание, уведомления ─────────────────────────

def settle_funding(cfg: LadderConfig, deps: LadderDeps, report: LadderReport) -> None:
    """Опубликованные ставки по отметкам часов удержания: открытые — в фандинг сделки, закрытые (settling) — доплата."""
    now = deps.now_ms()
    for row in journal.load_ladders(cfg.name, ("open", "settling")):
        obj, marks = load_dca(row.state) if row.kind == "dca" else load_grid(row.state)
        if not marks:
            if row.status == "settling":
                row.status = "closed"
                journal.save_ladder(row)
            continue
        try:
            rates = deps.funding(row.symbol, min(marks) - 1, now)
        except Exception as e:
            report.errors.append(f"{row.symbol}: фандинг не загружен ({str(e)[:80]})")
            continue
        paid = settle_marks(marks, rates, now - FUNDING_EXPIRE_MS)
        obj.funding += paid
        row.state = dump_state(obj, marks)
        if row.status == "open":
            journal.save_ladder(row)
            continue
        row.pnl_usd -= paid
        row.status = "settling" if marks else "closed"
        journal.close_ladder(row, -paid)


def run_cycle(cfg: LadderConfig, deps: LadderDeps) -> LadderReport:
    if cfg.kind == "dca":
        return run_dca(cfg, deps)
    if cfg.kind == "grid":
        return run_grid(cfg, deps)
    raise ValueError(f"{cfg.name}: неизвестный тип модуля {cfg.kind}")


def is_due(cfg: LadderConfig, last_run: datetime | None, now: datetime) -> bool:
    return last_run is None or (now - last_run).total_seconds() >= LADDER_EVERY_MIN * 60


def _opened_line(row: LadderRow) -> str:
    what = "бот" if row.kind == "dca" else "сетка"
    px = row.state.get("first") if row.kind == "dca" else row.state.get("p0")
    size = f"объём цикла ${row.deposit:,.0f}" if row.kind == "dca" else f"депозит ${row.deposit:,.0f}"
    return (f"🟢 {what} {row.symbol} старт {_fmt_ts(row.start_ts)} UTC @ {px:.6g} | {size} | место {row.rank} | "
            f"{row.note or ''}")


def _closed_line(row: LadderRow) -> str:
    what = "бот" if row.kind == "dca" else "сетка"
    mark = "✅" if (row.pnl_usd or 0) > 0 else "❌"
    fills = f"докупок {row.fills}" if row.kind == "dca" else f"тейков {row.fills}"
    days = (row.end_ts - row.start_ts) / DAY if row.end_ts and row.start_ts else 0
    return (f"{mark} {what} {row.symbol} закрыт ({REASON_RU.get(row.reason, row.reason)}) | {fills} | "
            f"${row.pnl_usd:+.2f} | {days:.1f} дн.")


def format_report(cfg: LadderConfig, rep: LadderReport) -> str | None:
    lines = [_opened_line(r) for r in rep.opened] + [_closed_line(r) for r in rep.closed]
    if not lines:
        return None
    return f"<b>{cfg.name}</b> (DRY) {rep.regime or ''}\n" + "\n".join(lines)


def run_module(cfg: LadderConfig, send: SendFn, log, deps: LadderDeps) -> None:
    state = journal.get_state(cfg.name)
    if not state.enabled:
        return
    try:
        rep = run_cycle(cfg, deps)
    except Exception as e:
        log.error(f"[BREAKOUT] {cfg.name}: цикл упал: {e}", exc_info=True)
        journal.record_run(cfg.name, None, str(e)[:500])
        return
    err = (f"пропущено {len(rep.errors)}: " + "; ".join(rep.errors[:5])) if rep.errors else None
    journal.record_run(cfg.name, rep.regime, err)
    if rep.opened or rep.closed:
        log.info(f"[BREAKOUT] {cfg.name}: {rep.regime}, стартов {len(rep.opened)}, закрыто {len(rep.closed)}, "
                 f"ошибок данных {len(rep.errors)}")
    text = format_report(cfg, rep)
    if text and state.chat_id:
        send(state.chat_id, text)
