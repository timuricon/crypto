"""
REAL-слой BREAKOUT: сделка модели (строка журнала) зеркалится на бирже как «реальная нога» той же строки.

Модель (бары, правила бэктеста) решает — REAL исполняет:
  вход модели → рыночный ордер со стопом; объём — от капитала биржи: риск real_risk_pct / расстояние стопа модели,
    не больше 30% капитала, к шагу лота; меньше минимума биржи — до минимума, если риск ≤ 1.5× целевого, иначе пропуск;
  стоп на бирже: начальный и безубыток — от ФАКТИЧЕСКОГО входа, трейлинг — уровень модели; только в сторону сделки;
    после переноса стоп перечитывается с биржи; новый стоп уже за ценой → закрытие по рынку;
  выход модели при живой позиции → закрытие по рынку; стоп сработал на бирже → факт из closed-pnl с момента входа;
    факта нет — тревога, оценку за факт не выдаём;
  сверка: нога в журнале без позиции на бирже; позиция на бирже без ноги в журнале; стоп на бирже ≠ журнала;
  автостоп счёта (вариант B, владелец 25.11): просадка от максимума ≥ 30% → входы REAL всех модулей выключены, открытые
    ноги держат свои стопы на бирже, тревога со списком; ≥ 35%, команда «/breakout real closeall confirm» или автостоп
    старого бота → все ноги закрываются, старые стратегии останавливаются; включить снова — только вручную
    (/breakout real reset; при автостопе входов — и с открытыми ногами).
Аудит v13 (ChatGPT 25.11): индекс просадки ведётся и при выключенном REAL (с первого включения); «закрыть все» в пути
  запрещает входы и включение, перепроверка перед ордером; потолок номинала счёта REAL_GROSS_MAX; окно «сломалось» — по
  закрытию ноги; сплит при живой ноге — поля ноги в новые цены и остановка входов до сверки (вход на бирже ≠ журналу —
  стоп не трогаем).
REAL-сетки (grid_real.py) — в той же сверке: их худший случай входит в открытый риск счёта, активы сеток заняты для ног,
  автостоп выключает и закрывает сетки.
Включение REAL — по модулю (/breakout real on МОДУЛЬ confirm или кнопка с подтверждением), по умолчанию выключено; выключение прекращает новые входы,
  открытые ноги ведутся до выхода.
"""
from __future__ import annotations

import math

import time
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone

from breakout import grid_real, journal, risk_pool, sides, spot_leg
from breakout.config import (
    BREAKDOWN_TRADES, MAX_NOTIONAL, MODULES, REAL_ENTRY_RETRY_MAX_MS, REAL_KILL_DRAWDOWN, REAL_KILL_HARD, REAL_LEVERAGE,
    REAL_KP_START_MAX, REAL_LIQ_PAD, REAL_GROSS_MAX, REAL_OPEN_RISK_MAX, REAL_ROUND_UP_MAX, SIDE_MARK, GRID_REAL, ModuleConfig,
)
from breakout.engine import RSI2_LOW, STRONG_RSI, Position, SymbolView, be_level, exposure_of, golden_gap, regime_run_days, retest_target, rsi2
from breakout.exchange import BybitClient, CloseFact, LivePosition, round_to_step, sized_qty

LIVE = ("opening", "open", "closing")
READ_RETRIES, READ_PAUSE = 4, 0.7
HOUR_MS = 3_600_000


@dataclass
class RealReport:
    lines: list[str] = field(default_factory=list)
    alerts: list[str] = field(default_factory=list)

    def text(self, module: str) -> str | None:
        rows = self.lines + [f"⚠️ {a}" for a in self.alerts]
        return f"💰 <b>{module}</b> REAL\n" + "\n".join(rows) if rows else None


def _now_ms() -> int:
    return int(time.time() * 1000)


def _guarded(report: RealReport, what: str, fn, *args, **kwargs) -> bool:
    """Шаг по одной ноге: сбой (API, инструмент) — тревога, остальные ноги модуля обрабатываются дальше (аудит v9)."""
    try:
        fn(*args, **kwargs)
        return True
    except Exception as e:
        report.alerts.append(f"{what}: сбой — {str(e)[:200]}; повтор при следующей сверке")
        return False


def _once_per_hour(key: str) -> bool:
    """Тревога не чаще раза в час по ключу (без привыкания к повторам каждые 5 минут)."""
    last = int(journal.account_get(key) or 0)
    if _now_ms() - last < HOUR_MS:
        return False
    journal.account_set(key, str(_now_ms()))
    return True


# ───────────────────────── стоп ─────────────────────────

def stop_target(pos: Position) -> float:
    """Стоп для биржи: уровни от входа (начальный, безубыток) — от фактического входа; трейлинг — уровень модели;
    никогда не ослабляется относительно уже выставленного."""
    shift = (pos.real_entry or pos.entry) - pos.entry
    anchored = be_level(pos) if pos.be_done else pos.stop_init
    level = pos.stop + shift if abs(pos.stop - anchored) <= 1e-12 * max(1.0, abs(anchored)) else pos.stop
    if pos.real_stop is None:
        return level
    return max(level, pos.real_stop) if pos.direction == "LONG" else min(level, pos.real_stop)


MANUAL_GAP = 0.003       # выход лучше стопа больше чем на 0.3%: стоп так не исполняется — закрыли вне бота


def take_target(cfg: ModuleConfig, pos: Position) -> float | None:
    """Цель для биржи — цель модели, сдвинутая на фактический вход; None — у модуля её нет или она ниже нуля (стоп дальше 1/3 цены)."""
    if not cfg.real_take:
        return None
    level = retest_target(pos, cfg) + (pos.real_entry or pos.entry) - pos.entry
    return level if level > 0 else None


def hold_take(cfg: ModuleConfig, pos: Position, client: BybitClient, here: LivePosition, report: RealReport) -> None:
    """Цель стоит на бирже: нет её или стоит не там — выставить; цена уже за целью — закрыть по рынку."""
    target = take_target(cfg, pos)
    if target is None or pos.real_status != "open":
        return
    want, tick = client.take_price(pos.symbol, pos.direction, target), client.instrument(pos.symbol).tick
    if here.take is not None and abs(here.take - want) <= tick / 2:
        return
    price = client.trigger_price(pos.symbol, cfg.real_trigger)
    if pos.sign * (price - want) >= 0:
        close_leg(cfg, pos, client, report, f"цель {want:.6g} уже достигнута")
        return
    client.set_take(pos.symbol, pos.direction, want, cfg.real_trigger)
    report.lines.append(f"🎯 {pos.symbol}: цель на бирже {want:.6g}")


def exchange_close_reason(pos: Position, fact: CloseFact, take: float | None = None) -> str:
    """Причина закрытия, которое бот не отправлял (07.12, владелец): стоп на бирже исполняется по стопу или хуже;
    выход заметно лучше подтверждённого стопа — позицию закрыли вне бота (владелец вручную); у цели — сработала цель."""
    if take is not None and pos.sign * (fact.avg_exit - take) >= -MANUAL_GAP * take:
        return "цель на бирже"
    if not pos.real_stop:
        return "закрыто на бирже"
    if pos.direction == "LONG":
        better = fact.avg_exit > pos.real_stop * (1 + MANUAL_GAP)
    else:
        better = fact.avg_exit < pos.real_stop * (1 - MANUAL_GAP)
    return "закрыто вне бота (владелец вручную)" if better else "стоп на бирже"


def here_of(client: BybitClient, pos: Position) -> LivePosition | None:
    """Позиция этой ноги на бирже сейчас."""
    return sides.find(client.positions(), pos.symbol, pos.direction)


def _beyond(pos: Position, price: float, stop: float) -> bool:
    return price <= stop if pos.direction == "LONG" else price >= stop


def set_stop_verified(cfg: ModuleConfig, pos: Position, client: BybitClient, target: float, report: RealReport) -> None:
    """Выставить стоп и перечитать его с биржи; стоп уже за ценой (того типа, по которому он срабатывает) — закрыть."""
    price = client.trigger_price(pos.symbol, cfg.real_trigger)
    if _beyond(pos, price, target):
        close_leg(cfg, pos, client, report, f"стоп {target:.6g} уже за ценой {price:.6g}")
        return
    want = client.stop_price(pos.symbol, pos.direction, target)
    tick = client.instrument(pos.symbol).tick
    for attempt in range(2):
        client.set_stop(pos.symbol, pos.direction, target, cfg.real_trigger)
        live = here_of(client, pos)
        if live is None:
            return                                   # закрылась между вызовами — разберёт сверка
        if live.stop is not None and abs(live.stop - want) <= tick / 2:
            pos.real_stop = want
            return
    if live.stop is None:                            # позиция без защиты — не держим (аудит v9)
        close_leg(cfg, pos, client, report, "стоп на бирже не выставился")
        return
    if _beyond(pos, want, live.stop):                # стоп ближе к цене — риск меньше: принять (аудит v11)
        pos.real_stop = live.stop                     # пишется в журнал вызывающим (adopt / follow_leg)
        if _once_per_hour(f"closer_stop:{pos.id}"):
            report.alerts.append(f"{pos.symbol}: стоп на бирже {live.stop} ближе нужного {want:.6g} — принят")
        return
    close_leg(cfg, pos, client, report, f"стоп на бирже {live.stop} дальше нужного {want:.6g} (аудит v11)")


# ───────────────────────── вход ─────────────────────────

CROSS_MARGIN = "REGULAR_MARGIN"   # решение владельца 10.11 (раунд 63b): REAL — только кросс-маржа; при изолированной
                                  # и плече 5 ликвидация раньше стопа у 21–26% сделок C41r и LAG_DEEP-F


def outside_real_variant(cfg: ModuleConfig, pos: Position) -> str | None:
    """Сделка модели не входит в REAL-вариант модуля (фильтр или потолок) → причина пропуска; DRY ведёт её дальше."""
    long = pos.direction == "LONG"
    if cfg.real_yields and pos.symbol == cfg.real_yields[0] and journal.get_state(cfg.real_yields[1]).real:
        return f"вне REAL-варианта: {pos.symbol} отдан модулю {cfg.real_yields[1]} (447)"
    if long and cfg.real_rise90_max is not None and (pos.rise90 is None or pos.rise90 > cfg.real_rise90_max):
        return f"вне REAL-варианта: rise90 {pos.rise90} > {cfg.real_rise90_max}"
    floor = cfg.real_btc_from_max365_min
    if long and floor is not None and (pos.btc_from_max365 is None or pos.btc_from_max365 < floor):
        return f"вне REAL-варианта: BTC от максимума 365 дней {pos.btc_from_max365} < {floor} (P48)"
    deep = cfg.real_short_btc_e200_min
    if not long and deep is not None and (pos.btc_e200_atr is None or pos.btc_e200_atr < deep):
        return f"вне REAL-варианта: BTC от EMA200 {pos.btc_e200_atr} ATR < {deep} (343, не шортить вдогонку)"
    quiet = cfg.real_bull_days_min
    if not long and quiet is not None and (pos.btc_bull_days is None or pos.btc_bull_days <= quiet):
        return f"вне REAL-варианта: после BULL у BTC прошло {pos.btc_bull_days} дн., нужно больше {quiet} (411)"
    if cfg.real_btc_drop30_min is not None and (pos.btc_drop30 is None or pos.btc_drop30 <= cfg.real_btc_drop30_min):
        return f"вне REAL-варианта: btc_drop30 {pos.btc_drop30} ≤ {cfg.real_btc_drop30_min} ATR (F)"
    if cfg.real_max_positions is not None:
        held = len(journal.load_real(cfg.name, ("opening", "open")))
        if held >= cfg.real_max_positions:
            return f"потолок REAL модуля: открыто {held} из {cfg.real_max_positions}"
    return None


def margin_problem(client: BybitClient) -> str | None:
    mode = client.margin_mode()
    return None if mode == CROSS_MARGIN else f"режим маржи счёта {mode or 'неизвестен'}, нужен кросс ({CROSS_MARGIN})"


def open_leg(cfg: ModuleConfig, pos: Position, client: BybitClient, live: dict[str, LivePosition],
             report: RealReport) -> None:
    if pos.symbol in live:
        _skip(pos, "на бирже уже есть позиция по символу (режим одной позиции)", report)
        return
    held = {sides.place(p.symbol, p.direction) for m in MODULES for p in journal.load_real(m, LIVE) if p.id != pos.id} | grid_real.busy_places()
    twin = sides.rival(pos.symbol, pos.direction, [*live, *sorted(held)])
    if twin:
        _skip(pos, f"на бирже уже есть позиция по тому же активу ({twin}) — одна позиция на базовый актив", report)
        return
    problem = margin_problem(client)
    if problem:
        _skip(pos, f"{problem} — вход REAL пропущен", report)
        report.alerts.append(f"⚠️ {problem}: новые входы REAL пропускаются, верни кросс-маржу в настройках Bybit")
        return
    equity = client.equity()
    price = client.last_price(pos.symbol)
    trig = price if cfg.real_trigger == "LastPrice" else client.trigger_price(pos.symbol, cfg.real_trigger)
    if _beyond(pos, trig, pos.stop):
        _skip(pos, f"цена {trig:.6g} ({cfg.real_trigger}) уже за стопом модели {pos.stop:.6g}", report)
        return
    target = min(equity * risk_share(cfg, pos.sign) / pos.risk, MAX_NOTIONAL * equity / price)
    on_spot = spot_leg.spot_blocker(cfg, pos, client, target * price, equity) is None
    inst = client.spot_instrument(pos.symbol) if on_spot else client.instrument(pos.symbol)       # у спота лот мельче (459)
    qty, note = sized_qty(inst, price, target, REAL_ROUND_UP_MAX)
    if qty <= 0:
        _skip(pos, note, report)
        return
    if qty * price > MAX_NOTIONAL * equity:         # округление вверх не должно пробить потолок объёма (аудит v11)
        _skip(pos, f"после округления объём ${qty * price:.2f} > {100 * MAX_NOTIONAL:.0f}% капитала", report)
        return
    foreign, unbounded = foreign_risk(live)
    if unbounded:
        _skip(pos, f"на бирже чужие позиции без стопа ({', '.join(unbounded)}) — риск счёта не ограничен", report)
        return
    new_leg = risk_pool.Leg(cfg.name, cfg.asset, pos.sign, qty * pos.risk)
    verdict = risk_pool.admit(pool_legs(equity, foreign), new_leg, equity, REAL_OPEN_RISK_MAX)   # 322: направления; 460: потолок 20%
    while (not verdict.ok or verdict.note) and grid_real.freeze_one(client, report):   # 322: сначала докупки K+
        verdict = risk_pool.admit(pool_legs(equity, foreign), new_leg, equity, REAL_OPEN_RISK_MAX)
    if not verdict.ok:
        _skip(pos, verdict.note, report)
        return
    if verdict.note:
        report.lines.append(f"🟠 {pos.symbol}: {verdict.note}")
    gross = gross_notional(live) + qty * price
    if gross > REAL_GROSS_MAX * equity:
        _skip(pos, f"потолок номинала счёта: ${gross:.2f} > {REAL_GROSS_MAX:g} × капитал ${equity:.2f}", report)
        return
    stop_now = blocked_for(cfg.name)                # перепроверка прямо перед ордером: «закрыть все», «off» модуля,
    if stop_now:                                    # остановка до сверки (аудит v13; Qwen 25.11)
        _skip(pos, stop_now, report)
        return
    if on_spot:
        if spot_leg.open_spot(cfg, pos, client, qty, stop_target, report):
            return
        qty, note = sized_qty(client.instrument(pos.symbol), price, target, REAL_ROUND_UP_MAX)    # отказ: та же сделка лотом перпа
        if qty <= 0:
            _skip(pos, note, report)
            return
    one_way = sides.prepare(client, pos.symbol, pos.direction, held)
    if one_way:
        _skip(pos, one_way, report)
        return
    leverage = leg_leverage(price, pos.risk)
    lev_note = f"плечо ×{leverage} (стоп {100 * pos.risk / price:.1f}% от цены)" if leverage < REAL_LEVERAGE else ""
    client.set_leverage(pos.symbol, leverage)       # до статуса «opening»: сбой здесь — ордера нет, вход повторится в окне
    pos.real_status, pos.real_note = "opening", "; ".join(x for x in (note, lev_note) if x) or None
    journal.save_position(pos)
    client.open_market(pos.symbol, pos.direction, qty, price - pos.sign * pos.risk, cfg.real_trigger, f"BO{pos.id}E")
    adopt(cfg, pos, client, report)


def risk_share(cfg: ModuleConfig, sign: int) -> float:
    """Доля капитала на REAL-сделку: у лонгов модуля она может быть своей."""
    return cfg.real_long_risk_pct if sign > 0 and cfg.real_long_risk_pct is not None else cfg.real_risk_pct


def risk_text(cfg: ModuleConfig) -> str:
    long, short = risk_share(cfg, 1), risk_share(cfg, -1)
    return f"{100 * short:g}%" if long == short else f"{100 * long:g}% в лонг и {100 * short:g}% в шорт"


def leg_leverage(price: float, stop_distance: float) -> int:
    """Плечо ноги: ликвидация дальше стопа с запасом REAL_LIQ_PAD (152: у 22% сделок C41r стоп шире 19% от цены —
    при плече 5 на изолированной марже ликвидация раньше стопа). min(REAL_LEVERAGE, ⌊1 / (стоп / цена + запас)⌋) ≥ 1."""
    if price <= 0 or stop_distance <= 0:
        raise ValueError(f"плечо: цена {price} и ширина стопа {stop_distance} должны быть > 0")
    return max(1, min(REAL_LEVERAGE, math.floor(1 / (stop_distance / price + REAL_LIQ_PAD))))


def open_risk_cash(equity: float) -> float:
    """Открытый риск счёта, $: риск до стопов REAL-ног + худший случай живых REAL-сеток (как резерв сетки в счёте J)."""
    return legs_risk_cash(equity) + grid_real.reserve_cash()


def leg_risk_cash(p: Position, cfg: ModuleConfig, equity: float) -> float:
    """Риск живой REAL-ноги до стопа, $. Нога «opening» без факта (ответ биржи не получен) — по верхней границе:
    капитал × риск модуля × допуск округления (аудит v11)."""
    if not p.real_qty:
        return equity * risk_share(cfg, p.sign) * REAL_ROUND_UP_MAX if p.real_status == "opening" else 0.0
    gap = max(0.0, p.sign * ((p.real_entry or p.entry) - p.real_stop)) if p.real_stop else p.risk    # стоп в прибыли — риска нет (459)
    return p.real_qty * gap


def legs_risk_cash(equity: float) -> float:
    """Сумма риска до стопов всех живых REAL-ног (все модули), $."""
    return sum(leg_risk_cash(p, cfg, equity) for m, cfg in MODULES.items() for p in journal.load_real(m, LIVE))


def pool_legs(equity: float, foreign: float) -> list[risk_pool.Leg]:
    """Открытый риск счёта по ногам для общего лимита (322): ноги REAL с направлением и активом модуля, худший случай
    REAL-сеток по их направлению, чужие позиции — без направления."""
    legs = [risk_pool.Leg(m, cfg.asset, p.sign, leg_risk_cash(p, cfg, equity))
            for m, cfg in MODULES.items() for p in journal.load_real(m, LIVE)]
    legs += [risk_pool.Leg(s.model, "crypto", 1 if s.direction == "LONG" else -1, grid_real.risk_cash(s))
             for s in grid_real.holding(grid_real.load_book())]
    if foreign > 0:
        legs.append(risk_pool.Leg("ЧУЖИЕ", "crypto", 0, foreign))
    return legs


def gross_notional(live: dict[str, LivePosition]) -> float:
    """Номинал счёта, $: позиции перпа на бирже (свои и чужие, по цене входа) кроме сеток + живые спот-ноги + сетки
    по полному номиналу всех уровней (аудит Qwen 25.11: неисполненные уровни сетки — тоже будущий номинал)."""
    grids = grid_real.busy_spots()
    return (sum(lp.size * lp.avg_price for s, lp in live.items() if s not in grids) + spot_leg.spot_capital()
            + grid_real.potential_notional())


def kill_flag() -> str | None:
    """Автостоп в любой стадии (входы, закрытие, команда «закрыть все», выключен) → причина запрета входов."""
    for key, why in (("killed", "сработал автостоп счёта"), ("kill_pending", "автостоп: закрытие позиций"),
                     ("kill_close", "команда «закрыть все» — закрытие на ближайшей проверке"),
                     ("kill_hold", "автостоп входов (просадка)")):
        if journal.account_get(key):
            return why
    return None


def my_spots() -> set[str]:
    """Места, занятые ногами модулей и сетками, — во всех написаниях (sides.spots)."""
    return {x for m in MODULES for p in journal.load_real(m, LIVE) for x in sides.spots(p.symbol, p.direction)} | grid_real.busy_spots()


def foreign_risk(live: dict[str, LivePosition]) -> tuple[float, list[str]]:
    """Позиции на бирже без живой ноги BREAKOUT и REAL-сетки (ручные, другие боты): риск до их стопов, $, и символы
    без стопа."""
    mine = my_spots()
    cash, unbounded = 0.0, []
    for sym in sorted(set(live) - mine):
        lp = live[sym]
        if lp.stop is None:
            unbounded.append(sym)
        else:
            cash += lp.size * abs(lp.avg_price - lp.stop)
    return cash, unbounded


def exit_text(cfg: ModuleConfig) -> str:
    """Почему на бирже только стоп; у модулей с целью о ней пишет hold_take."""
    if cfg.real_take:
        return ""
    return " | тейка нет: стоп идёт за ценой" if cfg.trail else " | тейка нет: выход по правилу модуля"


def adopt(cfg: ModuleConfig, pos: Position, client: BybitClient, report: RealReport) -> None:
    """Позиция открыта на бирже: фактический вход и объём в журнал, точный стоп от факта."""
    live = None
    for _ in range(READ_RETRIES):
        live = here_of(client, pos)
        if live is not None:
            break
        time.sleep(READ_PAUSE)
    if live is None or live.direction != pos.direction:
        pos.real_status = "error"
        pos.real_note = "ордер отправлен, позиции на бирже нет — проверь вручную"
        journal.save_position(pos)
        report.alerts.append(f"{pos.symbol}: {pos.real_note}")
        return
    pos.real_entry, pos.real_qty, pos.real_entry_ts, pos.real_status = live.avg_price, live.size, _now_ms(), "open"
    set_stop_verified(cfg, pos, client, stop_target(pos), report)
    journal.save_position(pos)
    slip = pos.sign * (pos.real_entry / pos.entry - 1) * 100
    report.lines.append(f"{SIDE_MARK[pos.direction]} вход {pos.symbol} {pos.real_qty:g} @ {pos.real_entry:.6g} "
                        f"(модель {pos.entry:.6g}, {spot_leg.slip_text(slip)}) | стоп {pos.real_stop or 0:.6g}{exit_text(cfg)}"
                        + (f" | {pos.real_note}" if pos.real_note else ""))
    _guarded(report, f"{pos.symbol} цель", hold_take, cfg, pos, client, live, report)


def _skip(pos: Position, why: str, report: RealReport) -> None:
    pos.real_status, pos.real_note = "skipped", why
    journal.save_position(pos)
    report.lines.append(f"⚪ {pos.symbol}: вход REAL пропущен — {why}")


# ───────────────────────── выход ─────────────────────────

def close_leg(cfg: ModuleConfig, pos: Position, client: BybitClient, report: RealReport, why: str,
              qty: float | None = None) -> None:
    """Закрыть ногу по рынку. Статус «closing» держится, пока позиция есть на бирже: сбой ордера или частичное
    исполнение — сверка повторит закрытие остатка (аудит v9); «closed» — только когда позиции нет."""
    pos.real_status = "closing"
    journal.save_position(pos)
    try:
        client.close_market(pos.symbol, pos.direction, qty or pos.real_qty, f"BO{pos.id}X{int(time.time())}")
    except Exception as e:
        report.alerts.append(f"{pos.symbol}: закрытие не отправлено ({str(e)[:150]}) — сверка повторит через 5 минут")
        return
    for _ in range(READ_RETRIES):
        time.sleep(READ_PAUSE)
        left = here_of(client, pos)
        if left is not None and left.direction == pos.direction:
            continue
        fact = client.closed_since(pos.symbol, pos.real_entry_ts or pos.entry_ts, pos.direction)
        if fact:
            record_close(pos, fact, why, report)
            return
    left = here_of(client, pos)
    if left is not None and left.direction == pos.direction:
        report.alerts.append(f"{pos.symbol}: после закрытия на бирже осталось {left.size:g} — сверка закроет остаток")
    else:
        report.alerts.append(f"{pos.symbol}: закрытие отправлено, факта на бирже пока нет — сверка повторит")


def record_close(pos: Position, fact: CloseFact, why: str, report: RealReport) -> None:
    pos.real_exit_price, pos.real_exit_ts, pos.real_pnl, pos.real_status = fact.avg_exit, fact.last_ts, fact.pnl, "closed"
    pos.real_note = "; ".join(x for x in (pos.real_note, why) if x)
    journal.save_position(pos)
    if fact.qty < 0.98 * (pos.real_qty or fact.qty):
        report.alerts.append(f"{pos.symbol}: закрыто {fact.qty:g} из {pos.real_qty:g} — проверь остаток")
    mark = "✅" if fact.pnl > 0 else "❌"
    report.lines.append(f"{mark} выход {SIDE_MARK[pos.direction]} {pos.symbol} @ {fact.avg_exit:.6g} ({why}) | "
                        f"${fact.pnl:+.2f} по бирже")


# ───────────────────────── сверка ─────────────────────────

def reconcile_leg(cfg: ModuleConfig, pos: Position, client: BybitClient, here: LivePosition | None,
                  report: RealReport) -> None:
    if here is None:
        fact = client.closed_since(pos.symbol, pos.real_entry_ts or pos.entry_ts, pos.direction)
        if fact:
            record_close(pos, fact, exchange_close_reason(pos, fact, take_target(cfg, pos)) if pos.real_status == "open" else "закрыто", report)
        elif pos.real_status == "opening":
            pos.real_status, pos.real_note = "error", "вход не исполнен (позиции нет)"
            journal.save_position(pos)
            report.alerts.append(f"{pos.symbol}: {pos.real_note}")
        elif _once_per_hour(f"waiting:{pos.id}"):
            report.alerts.append(f"{pos.symbol}: позиции на бирже нет, факта закрытия нет — жду")
    elif pos.real_status == "opening":
        adopt(cfg, pos, client, report)
    elif pos.real_status == "closing":
        close_leg(cfg, pos, client, report, "повтор закрытия", qty=here.size)
    elif here.direction != pos.direction:
        why = f"{pos.symbol}: на бирже {here.direction}, в журнале {pos.direction} — ручная сверка"
        journal.account_set("halt", why)
        report.alerts.append(f"🚨 {why}; новые входы REAL остановлены (после сверки — /breakout real resume)")
    elif here.size < 0.98 * pos.real_qty or here.size > 1.02 * pos.real_qty:
        why = f"{pos.symbol}: на бирже {here.size:g}, в журнале {pos.real_qty:g} — ручная сверка"
        journal.account_set("halt", why)          # аудит Qwen 25.11: риск счёта по журналу неверен — входы стоп
        if _once_per_hour(f"size:{pos.id}"):
            report.alerts.append(f"🚨 {why}; новые входы REAL остановлены (после сверки — /breakout real resume)")


def recover_errors(cfg: ModuleConfig, client: BybitClient, live: dict[str, LivePosition], report: RealReport) -> None:
    """Нога «error» (ордер ушёл, позиция не появилась вовремя): позиция появилась позже — взять под управление."""
    mine = {x for m in MODULES for p in journal.load_real(m, LIVE) for x in sides.spots(p.symbol, p.direction)}
    for pos in journal.load_real(cfg.name, ("error",)):
        here = sides.find(live, pos.symbol, pos.direction)
        fresh = _now_ms() - (pos.entry_ts or 0) <= 24 * HOUR_MS
        if spot_leg.is_spot(pos):                          # аудит Qwen: спот «error» не выпадает из управления
            spot_leg.revive(cfg, pos, client, stop_target, report)
            continue
        if fresh and here is not None and here.direction == pos.direction and sides.place(pos.symbol, pos.direction) not in mine and not pos.real_qty:
            if not client.order_filled(pos.symbol, f"BO{pos.id}E"):     # аудит Qwen: позиция не от нашего ордера
                if _once_per_hour(f"notours:{pos.id}"):
                    report.alerts.append(f"{pos.symbol}: позиция на бирже не от ордера BO{pos.id}E — не беру")
                continue
            report.alerts.append(f"{pos.symbol}: позиция появилась на бирже после ошибки входа — беру под управление")
            adopt(cfg, pos, client, report)


def reconcile(cfg: ModuleConfig, client: BybitClient, live: dict[str, LivePosition], report: RealReport) -> None:
    for pos in journal.load_real(cfg.name, LIVE):
        if spot_leg.is_spot(pos):
            _guarded(report, f"{pos.symbol} сверка спота", spot_leg.reconcile_spot, cfg, pos, client,
                     stop_target, report)
            continue
        _guarded(report, f"{pos.symbol} сверка", reconcile_leg, cfg, pos, client, sides.find(live, pos.symbol, pos.direction), report)
    _guarded(report, "разбор ошибок входа", recover_errors, cfg, client, live, report)
    report.alerts.extend(foreign_positions(cfg, live))


def foreign_positions(cfg: ModuleConfig, live: dict[str, LivePosition]) -> list[str]:
    """Любая позиция на бирже без живой ноги BREAKOUT — раз в сутки на символ (аудит v9: раньше — только мажоры и
    акции, альты модулей cap100 не проверялись)."""
    mine = my_spots()
    today = datetime.now(timezone.utc).date().isoformat()
    out = []
    for sym in sorted(set(live) - mine):
        key = f"foreign:{sym}"
        if journal.account_get(key) != today:
            journal.account_set(key, today)
            out.append(f"{sym}: позиция на бирже не из BREAKOUT — " + ("входы в эту сторону пропускаются" if ":" in sym else
                       "один символ = одна позиция, входы по нему пропускаются"))
    return out


# ───────────────────────── правило «сломалось» ─────────────────────────

def recent_real_r(cfg: ModuleConfig) -> list[float]:
    """R модели по сделкам, чья REAL-нога закрылась после последнего включения REAL модуля, от старых к новым
    (аудит v13: по закрытию, не по входу — нога, открытая до выключения и закрытая после, тоже в счёт)."""
    since = int(journal.account_get(f"real_since:{cfg.name}") or 0)
    done = [p for p in journal.load_real(cfg.name, ("closed",))
            if p.status == "closed" and p.r_net is not None and (p.real_exit_ts or 0) >= since]
    return [p.r_net for p in sorted(done, key=lambda p: p.real_exit_ts or 0)]


def cusum_of(rs: list[float], k: float) -> float:
    """CUSUM недобора R: S = max(0, S + k − R) по сделкам от старых к новым."""
    s = 0.0
    for r in rs:
        s = max(0.0, s + k - r)
    return s


def breakdown_window(cfg: ModuleConfig) -> int:
    return cfg.breakdown_trades or BREAKDOWN_TRADES


def breakdown_reason(cfg: ModuleConfig, rs: list[float]) -> str | None:
    """Сработавшее правило «сломалось» по R сделок после включения REAL (162b) → описание, иначе None."""
    window = breakdown_window(cfg)
    last = rs[-window:]
    if cfg.breakdown_r is not None and len(last) == window and sum(last) / len(last) < cfg.breakdown_r:
        return f"средний R последних {window} сделок {sum(last) / len(last):+.2f} ниже порога {cfg.breakdown_r:+.2f}"
    if cfg.breakdown_cusum is not None:
        k, h = cfg.breakdown_cusum
        s = cusum_of(rs, k)
        if s > h:
            return (f"CUSUM недобора R {s:.1f} выше порога {h:.1f} (порог недобора k {k:+.2f}R = половина среднего R "
                    f"REAL-варианта в истории)")
    return None


def breakdown_alert(cfg: ModuleConfig) -> str | None:
    """Правило «сломалось» (средний R последних 30 сделок и / или CUSUM, 162b) → REAL модуля выключается (новых входов
    нет, открытые ноги ведутся до выхода). → текст тревоги, если сработало сейчас."""
    if (cfg.breakdown_r is None and cfg.breakdown_cusum is None) or not journal.get_state(cfg.name).real:
        return None
    reason = breakdown_reason(cfg, recent_real_r(cfg))
    if reason is None:
        return None
    journal.set_real(cfg.name, False)
    return (f"🚨 REAL {cfg.name} выключен правилом «сломалось»: {reason}. Открытые позиции ведутся до выхода. "
            f"Сегодня же показать Claude: если сделки те же, что в расчёте, включить обратно кнопкой, не выжидая.")


def breakdown_progress(cfg: ModuleConfig) -> str:
    rs = recent_real_r(cfg)
    parts = []
    if cfg.breakdown_r is not None:
        window = breakdown_window(cfg)
        last = rs[-window:]
        mean = f", средний R {sum(last) / len(last):+.2f}" if last else ""
        parts.append(f"{len(last)}/{window} сделок{mean}, порог {cfg.breakdown_r:+.2f}")
    if cfg.breakdown_cusum is not None:
        k, h = cfg.breakdown_cusum
        parts.append(f"CUSUM {cusum_of(rs, k):.1f} / {h:.1f}")
    return f" | контроль: {'; '.join(parts)}" if parts else ""


# ───────────────────────── шаг модуля ─────────────────────────

def module_active(module: str) -> bool:
    return journal.get_state(module).real or bool(journal.load_real(module, LIVE))


def any_active() -> bool:
    return (any(module_active(m) for m in MODULES) or grid_real.any_live()
            or any(grid_real.enabled(m) for m in GRID_REAL))


def any_live() -> bool:
    """Есть живые REAL-позиции BREAKOUT: ноги модулей или сетки."""
    return any(journal.load_real(m, LIVE) for m in MODULES) or grid_real.any_live()


def all_real_modules() -> list[str]:
    return [*MODULES, *GRID_REAL]


def sync_module(cfg: ModuleConfig, opened: list[Position], client: BybitClient) -> RealReport:
    """После цикла модели: сверка → выходы модели → стопы → новые входы (если REAL включён)."""
    report = RealReport()
    live = client.positions()
    reconcile(cfg, client, live, report)
    for pos in journal.load_real(cfg.name, ("open",)):
        if spot_leg.is_spot(pos):
            _guarded(report, f"{pos.symbol} сопровождение спота", spot_leg.follow_spot, cfg, pos, client,
                     stop_target, report)
        elif (here := sides.find(live, pos.symbol, pos.direction)) is not None and here.direction == pos.direction:
            _guarded(report, f"{pos.symbol} сопровождение", follow_leg, cfg, pos, client, here, report)
    alert = breakdown_alert(cfg)
    if alert:
        report.alerts.append(alert)
    blocked = entries_blocked(cfg)
    if blocked is None:
        live = client.positions()
        for pos in entry_candidates(cfg, opened):
            why = outside_real_variant(cfg, pos)
            if why:
                _skip(pos, why, report)
                continue
            if not _guarded(report, f"{pos.symbol} вход", open_leg, cfg, pos, client, live, report):
                leg = journal.load_by_id(pos.id)
                if leg is not None and leg.real_status == "opening":   # ордер мог уйти — сначала сверка (аудит v11)
                    report.alerts.append(f"{pos.symbol}: ответ биржи на вход не получен — новые входы цикла "
                                         f"остановлены до сверки")
                    break
            live = client.positions()
    elif opened and journal.get_state(cfg.name).real:
        report.alerts.append(f"новые входы REAL не делаются: {blocked}")
    return report


def split_real_leg(pos: Position, f: float) -> str:
    """Сплит акции при живой REAL-ноге (аудит v13): поля ноги — в новые цены, как у модели (иначе стоп считается от
    разницы новой модели и старого факта: лонг 100 / 90 после 2:1 → стоп 95 при цене 50 — закрытие по рынку).
    Входы REAL — до ручной сверки: пересчитала ли биржа позицию, подтверждает follow_leg (вход на бирже ≈ журнал)."""
    for name in ("real_entry", "real_stop"):
        value = getattr(pos, name)
        if value is not None:
            setattr(pos, name, value / f)
    if pos.real_qty is not None:
        pos.real_qty *= f
    why = f"сплит {pos.symbol} ×{1 / f:g} при живой REAL-ноге — сверь вход / объём / стоп на бирже"
    journal.account_set("halt", why)
    return f"🚨 {why}; новые входы REAL остановлены (после сверки — /breakout real resume)"


SPLIT_GUARD = 0.25            # вход на бирже отличается от журнала больше чем на 25% — стоп не трогаем


def entry_mismatch(pos: Position, here: LivePosition) -> str | None:
    """Цена входа на бирже ≠ журналу (сплит не пересчитан биржей или журналом) → описание; стоп по такой ноге не
    переставляется — расчёт уровня от неверного входа может ослабить стоп или закрыть ногу зря."""
    if not pos.real_entry or here.avg_price <= 0 or abs(here.avg_price / pos.real_entry - 1) <= SPLIT_GUARD:
        return None
    return f"{pos.symbol}: вход на бирже {here.avg_price:.6g}, в журнале {pos.real_entry:.6g} — стоп не трогаю, сверь"


def sync_grids(client: BybitClient) -> RealReport:
    """REAL-сетки (grid_real): шаг живых сессий, новые — по блокировкам и допуску счёта (риск ног + чужие стопы)."""
    report = RealReport()
    taken = {sides.place(p.symbol, p.direction) for m in MODULES for p in journal.load_real(m, LIVE)}

    def heat(equity: float) -> float:
        foreign, unbounded = foreign_risk(client.positions())
        return math.inf if unbounded else legs_risk_cash(equity) + foreign

    def blocked(module: str) -> str | None:
        return blocked_for(module) or margin_problem(client)

    def pool_check(s: grid_real.RealGrid, equity: float) -> str | None:
        """K+: старт сессии — через общий лимит (322), у старта он ниже потолка счёта (460); K+ слабее всех — без превышения."""
        foreign, unbounded = foreign_risk(client.positions())
        if unbounded:
            return f"на бирже чужие позиции без стопа ({', '.join(unbounded)}) — риск счёта не ограничен"
        v = risk_pool.admit(pool_legs(equity, foreign), risk_pool.Leg(s.model, "crypto", 1, grid_real.risk_cash(s)),
                            equity, REAL_KP_START_MAX, REAL_KP_START_MAX)
        return None if v.ok and not v.note else (v.note or "общий лимит риска")

    def over_hard() -> bool:
        equity = client.equity()
        foreign, _ = foreign_risk(client.positions())
        return risk_pool.account_risk(pool_legs(equity, foreign)) > REAL_OPEN_RISK_MAX * equity

    grid_real.sync(client, blocked, heat, taken, report, lambda: gross_notional(client.positions()), pool_check, over_hard)
    return report


def follow_leg(cfg: ModuleConfig, pos: Position, client: BybitClient, here: LivePosition, report: RealReport) -> None:
    """Выход модели → закрыть; иначе подтянуть стоп на бирже к уровню модели."""
    if pos.status == "closed":
        close_leg(cfg, pos, client, report, f"выход модели ({pos.exit_reason})")
        return
    mismatch = entry_mismatch(pos, here)
    if mismatch:
        journal.account_set("halt", mismatch)
        if _once_per_hour(f"mismatch:{pos.id}"):
            report.alerts.append(f"🚨 {mismatch}; новые входы REAL остановлены (после сверки — /breakout real resume)")
        return
    target = stop_target(pos)
    tick = client.instrument(pos.symbol).tick
    stale = pos.real_stop is None or here.stop is None or abs(here.stop - pos.real_stop) > tick / 2
    if stale or abs(target - pos.real_stop) > tick / 2:
        set_stop_verified(cfg, pos, client, target, report)
        journal.save_position(pos)
    hold_take(cfg, pos, client, here, report)


def entries_blocked(cfg: ModuleConfig) -> str | None:
    """Почему новые REAL-входы модуля сейчас запрещены (None — можно)."""
    return blocked_for(cfg.name)


def blocked_for(module: str) -> str | None:
    """Почему новые REAL-входы модуля или сетки сейчас запрещены (None — можно)."""
    from core.config import IS_DRY_RUN
    if not journal.get_state(module).real:
        return "REAL модуля выключен"
    if IS_DRY_RUN:
        return "бот запущен в TRADE_MODE=DRY_RUN"
    if trade_mode() == "TESTNET":
        return "TRADE_MODE=TESTNET — адрес биржи боевой, режим не поддерживается"
    stop_now = kill_flag()
    if stop_now:
        return stop_now
    if journal.account_get("halt"):
        return f"остановка до ручной сверки: {journal.account_get('halt')}"
    if journal.account_get("guard_failed"):
        return f"автостоп не проверен с {journal.account_get('guard_failed')} (сбой API) — входы ждут успешной проверки"
    return None


def entry_candidates(cfg: ModuleConfig, opened: list[Position]) -> list[Position]:
    """Сделки модели без REAL-ноги: открытые в этом цикле и свежие, чей вход не состоялся из-за сбоя (аудит v9)."""
    window = min(cfg.bar_ms // 4, REAL_ENTRY_RETRY_MAX_MS)
    ids = {p.id for p in opened}
    fresh = [p for p in journal.load_positions(cfg.name, ("open",))
             if p.real_status is None and p.id not in ids and _now_ms() - (p.entry_ts or 0) <= window]
    out = []
    for p in [*(journal.load_by_id(p.id) for p in opened), *fresh]:
        if p is not None and p.status == "open" and p.real_status is None:
            out.append(p)
    return out


# ───────────────────────── автостоп и включение ─────────────────────────

def check_kill(client: BybitClient) -> str | None:
    """Автостоп счёта (вариант B, 25.11). Просадка от максимума ≥ REAL_KILL_DRAWDOWN — входы REAL выключены, открытые
    ноги держат свои стопы на бирже, тревога со списком; ≥ REAL_KILL_HARD или команда «закрыть все» — закрыть всё.
    Автостоп старого бота (от суммы пополнения в .env) не участвует (аудит GLM 25.11: вывод денег или устаревшая сумма
    давали ложное «закрыть всё»; старые стратегии в REAL закрыты патчем 164). → текст тревоги, если сработало сейчас."""
    pending, hold = journal.account_get("kill_pending"), journal.account_get("kill_hold")
    if not guard_needed():
        return None
    equity, index, peak = update_nav(client)
    drawdown = 1 - index / peak if peak > 0 else 0.0
    if pending or journal.account_get("kill_close") or drawdown >= REAL_KILL_HARD:
        return close_all(client, drawdown, equity, bool(pending))
    if drawdown >= REAL_KILL_DRAWDOWN and not hold:
        return hold_alert(drawdown, equity)
    if hold and not any_live():
        journal.account_set("kill_hold", "")
        journal.account_set("killed", datetime.now(timezone.utc).isoformat(timespec="minutes"))
        return ("🚨 <b>АВТОСТОП REAL</b>: открытых ног больше нет (вышли по своим стопам / правилам). REAL выключен. "
                "Включить снова — /breakout real reset, затем /breakout real on МОДУЛЬ confirm.")
    return None


def guard_needed() -> bool:
    """Проверять автостоп: REAL хоть раз стартовал и не выключен автостопом (аудит v13: просадка считается и пока все
    модули выключены — иначе убыток счёта за это время выпадал из индекса), либо идёт автостоп / «закрыть все»."""
    if journal.account_get("killed"):
        return False
    return bool(journal.account_get("start_equity") or any(journal.account_get(k) for k in
                                                           ("kill_pending", "kill_hold", "kill_close")) or any_active())


def hold_alert(drawdown: float, equity: float) -> str:
    """Мягкий автостоп: входы выключены, ноги держат стопы; список ног и риск до стопов."""
    journal.account_set("kill_hold", datetime.now(timezone.utc).isoformat(timespec="minutes"))
    for module in all_real_modules():
        journal.set_real(module, False)
    legs = [p for m in MODULES for p in journal.load_real(m, LIVE)]
    risk = sum(abs((p.real_entry or 0) - (p.real_stop or 0)) * (p.real_qty or 0) for p in legs)
    rows = [f"  {SIDE_MARK.get(p.direction, '')} {p.symbol} {p.module}: вход {p.real_entry}, стоп {p.real_stop}"
            for p in legs] + [x for x in grid_real.status_lines() if x.startswith("    ")]
    return (f"🚨 <b>АВТОСТОП REAL (входы)</b>: просадка от максимума {100 * drawdown:.0f}% (капитал ${equity:,.2f}; ввод и "
            f"вывод денег не в счёт). Новые входы REAL выключены; открытые ноги ({len(legs)}) держат свои стопы на "
            f"бирже, риск до стопов ≈ ${risk:,.2f}. При {100 * REAL_KILL_HARD:.0f}% — закрытие всего автоматически.\n"
            + "\n".join(rows)
            + "\nЗакрыть всё сейчас — /breakout real closeall confirm; продолжить после разбора — /breakout real reset.")


def request_close_all() -> str:
    """Команда владельца «закрыть все»: закрытие на ближайшей проверке автостопа."""
    journal.account_set("kill_close", datetime.now(timezone.utc).isoformat(timespec="minutes"))
    for module in all_real_modules():
        journal.set_real(module, False)
    return ("Принято: REAL выключен, все позиции BREAKOUT закрываются на ближайшей проверке (≤ 5 минут). Позиции "
            "не из BREAKOUT бот не трогает — их список придёт в итоге.")


def close_all(client: BybitClient, drawdown: float, equity: float, pending: bool) -> str | None:
    """Жёсткий автостоп: REAL выключен, все ноги закрыты, старые стратегии остановлены (повтор, пока не закрыто)."""
    if not pending:
        journal.account_set("kill_pending", datetime.now(timezone.utc).isoformat(timespec="minutes"))
    for module in all_real_modules():      # сначала выключить всё: новых входов нет даже при сбое закрытия (аудит v9)
        journal.set_real(module, False)
    report, live = RealReport(), client.positions()
    for module, cfg in MODULES.items():
        for pos in journal.load_real(module, ("error",)):       # спот «error» с найденной покупкой — тоже продать
            if spot_leg.is_spot(pos):
                _guarded(report, f"{pos.symbol} спот: поиск покупки", spot_leg.revive, cfg, pos, client, stop_target,
                         report)
        for pos in journal.load_real(module, LIVE):
            if spot_leg.is_spot(pos):
                if pos.real_status == "opening":           # сначала факт покупки (аудит Qwen 25.11), потом продажа
                    _guarded(report, f"{pos.symbol} спот: факт покупки", spot_leg.adopt_spot, cfg, pos, client,
                             stop_target, report)
                if pos.real_status in ("open", "closing"):
                    _guarded(report, f"{pos.symbol} автостоп спота", spot_leg.close_spot, cfg, pos, client, report,
                             "автостоп счёта")
                continue
            here = sides.find(live, pos.symbol, pos.direction)
            if here is None or here.direction != pos.direction:
                continue                   # сначала сверка: записать факт закрытия / разобрать «opening»
            if pos.real_status == "opening" and not client.order_filled(pos.symbol, f"BO{pos.id}E"):
                continue                   # позиция не от нашего ордера — не трогаем
            _guarded(report, f"{pos.symbol} автостоп", close_leg, cfg, pos, client, report, "автостоп счёта",
                     qty=here.size)
    grid_real.close_all(client, report, "автостоп счёта")
    if any_live():
        return None if pending else ("🚨 <b>АВТОСТОП REAL</b>: закрытие позиций начато, не всё закрыто — повтор каждые "
                                     "5 минут.\n" + "\n".join(report.lines + report.alerts))
    owner = bool(journal.account_get("kill_close"))
    for key in ("kill_pending", "kill_hold", "kill_close"):
        journal.account_set(key, "")
    journal.account_set("killed", datetime.now(timezone.utc).isoformat(timespec="minutes"))
    try:
        from engine.strategy_runner import stop_all_strategies
        stop_all_strategies()
    except Exception as e:
        report.alerts.append(f"старые стратегии не остановлены: {e}")
    why = ("команда владельца «закрыть все»" if owner
           else f"просадка от максимума {100 * drawdown:.0f}% (капитал ${equity:,.2f}; ввод и вывод денег не в счёт)"
           if drawdown >= REAL_KILL_DRAWDOWN else "автостоп (закрытие начато раньше)")
    others = sorted(client.positions())
    left = (f"\nНа счёте остались позиции не из BREAKOUT ({', '.join(others)}) — бот их не закрывает, реши вручную."
            if others else "")
    return (f"🚨 <b>АВТОСТОП REAL</b>: {why}. REAL всех модулей выключен, позиции BREAKOUT закрыты, старые стратегии "
            f"остановлены. Включить снова — /breakout real reset, затем /breakout real on МОДУЛЬ confirm.{left}\n"
            + "\n".join(report.lines + report.alerts))


def update_nav(client: BybitClient) -> tuple[float, float, float]:
    """Индекс доходности счёта (как у фонда): шаг = (капитал − чистый ввод за шаг) / капитал прошлого шага; максимум
    индекса — для автостопа от максимума. Ввод и вывод денег индекс не меняют. → (капитал, индекс, максимум)."""
    now, equity = _now_ms(), client.equity()
    last = journal.account_get("nav_equity") or journal.account_get("start_equity")
    if last is None or float(last) <= 0:
        _save_nav(equity, now, 1.0, 1.0)
        return equity, 1.0, 1.0
    since = int(journal.account_get("nav_ts") or now)
    flow = client.transfers_since(since, now) if now > since else 0.0
    index = float(journal.account_get("nav_index") or 1.0) * (equity - flow) / float(last)
    peak = max(float(journal.account_get("nav_peak") or 1.0), index)
    _save_nav(equity, now, index, peak)
    return equity, index, peak


def _save_nav(equity: float, ts: int, index: float, peak: float) -> None:
    journal.account_set_many({"nav_equity": f"{equity:.4f}", "nav_ts": str(ts), "nav_index": f"{index:.8f}",
                              "nav_peak": f"{peak:.8f}"})                # одной транзакцией (аудит Qwen 25.11)


def enable(module: str, client: BybitClient) -> str:
    from core.config import IS_DRY_RUN
    cfg = MODULES.get(module)            # модули с докупками (LADDERS) — только бумага, кроме сеток GRID_REAL
    if module not in GRID_REAL and (cfg is None or not cfg.real_candidate):
        raise ValueError(f"{module} — только наблюдение, REAL не предусмотрен")
    if IS_DRY_RUN:
        raise ValueError("бот запущен в TRADE_MODE=DRY_RUN — ордера на биржу не уходят")
    if trade_mode() == "TESTNET":       # аудит GLM: старый бот пишет testnet, а адрес — api.bybit.com (боевой)
        raise ValueError("TRADE_MODE=TESTNET не поддерживается: адрес биржи боевой. Нужен TRADE_MODE реального счёта")
    stop_now = kill_flag()
    if stop_now:
        raise ValueError(f"{stop_now} — сначала /breakout real reset")
    problem = margin_problem(client)
    if problem:
        raise ValueError(f"{problem} — REAL не включён")
    equity = client.equity()
    client.positions()                                 # проверка ключа и режима одной позиции
    if not sides.used() and client.hedge_mode():      # аудит Qwen: и на пустом счёте; sides — решение владельца
        raise ValueError("счёт в режиме хеджирования — BREAKOUT работает только в One-Way, REAL не включён")
    if equity <= 0:
        raise ValueError("капитал счёта 0")
    if not journal.account_get("start_equity"):
        journal.account_set("start_equity", f"{equity:.2f}")
        journal.account_set("started_at", datetime.now(timezone.utc).isoformat(timespec="minutes"))
    update_nav(client)             # аудит v13: индекс ведётся и при выключенном REAL — база не переносится, шаг считается
    if not journal.get_state(module).real:        # аудит GLM: повторное «on» не обнуляет окно правила «сломалось»
        journal.account_set(f"real_since:{module}", str(_now_ms()))   # окно правила «сломалось» начинается заново
    journal.set_real(module, True)
    if cfg is None:
        g = GRID_REAL[module]
        if g.kind == "AVG":
            return avg_text(module, equity)
        if g.kind == "NS":
            from breakout import nonstop
            return nonstop.enable_text(module, g, equity)
        return (f"💰 REAL сетки включён: {module} ({g.kind}). Капитал ${equity:,.2f}; худший случай сессии ≤ "
                f"{100 * g.budget:.0f}% капитала, до {g.max_sessions} сессий; лимитные ордера на уровнях; новая сессия — "
                f"когда её откроет DRY-модель (не позже {g.start_late_ms // 3_600_000} ч от старта). Мелкий капитал — "
                f"сессии с ордером меньше минимума биржи пропускаются.")
    return (f"💰 REAL включён: {module}. Капитал ${equity:,.2f}, автостоп — просадка {100 * REAL_KILL_DRAWDOWN:.0f}% от "
            f"максимума (ввод и вывод денег не в счёт). Риск на сделку {risk_text(cfg)}, плечо "
            f"до {REAL_LEVERAGE} (по ширине стопа), стоп по {cfg.real_trigger}.")


def avg_text(module: str, equity: float) -> str:
    """Что включается у бота усреднения: деньги под риском и что будет после стопа."""
    from breakout.config import AVG_GRIDS
    a, g = AVG_GRIDS[module], GRID_REAL[module]
    worst = a.deposit * g.max_sessions
    return (f"💰 REAL бота усреднения включён: {module}. До {g.max_sessions} ботов по ${a.deposit:.0f} ×{a.leverage}; худший "
            f"случай, если стоп у всех сразу, — ${worst:.0f} ({100 * worst / equity:.0f}% капитала ${equity:,.2f}), в общий "
            f"лимит риска он не входит. Вход — RSI 4 ч поднялся выше {a.rsi_level:.0f}; тейк +{100 * a.take:g}%, с "
            f"{a.easy_days}-го дня +{100 * a.easy_take:g}%; после стопа монета и место стоят до /breakout real avgok МОНЕТА. "
            f"Пул соберётся после закрытия ближайшей 4-часовой свечи.")


def live_check(symbol: str, client: BybitClient, trigger: str = "LastPrice") -> str:
    """Проверка связки с биржей минимальным лотом: лонг со стопом −3% → перенос стопа на −2% → закрытие по рынку →
    факт closed-pnl. Стоит комиссий порядка центов; только для символа без позиции."""
    dry_gate()
    if any(lp.symbol == symbol for lp in client.positions().values()):
        raise ValueError(f"по {symbol} уже есть позиция — выбери другой символ")
    inst, price, t0 = client.instrument(symbol), client.last_price(symbol), _now_ms()
    qty = max(inst.min_qty, round_to_step(1.2 * inst.min_notional / price, inst.qty_step, up=True))
    steps = [f"🧪 проверка REAL на {symbol}: {qty:g} × {price:.6g} ≈ ${qty * price:.2f}"]
    client.set_leverage(symbol, REAL_LEVERAGE)
    client.open_market(symbol, "LONG", qty, price * 0.97, trigger, f"BOCHK{t0}")
    live = None
    for _ in range(READ_RETRIES):
        live = sides.find(client.positions(), symbol, "LONG")
        if live:
            break
        time.sleep(READ_PAUSE)
    if live is None:
        return "\n".join(steps + ["❌ ордер отправлен, позиции нет — проверь вручную"])
    steps.append(f"✅ вход {live.size:g} @ {live.avg_price:.6g}, стоп на бирже {live.stop}")
    client.set_stop(symbol, "LONG", live.avg_price * 0.98, trigger)
    moved = sides.find(client.positions(), symbol, "LONG")
    want = client.stop_price(symbol, "LONG", live.avg_price * 0.98)
    ok = moved is not None and moved.stop is not None and abs(moved.stop - want) <= inst.tick / 2
    steps.append(f"{'✅' if ok else '❌'} стоп перенесён → {moved.stop if moved else '—'} (ожидалось {want:.6g})")
    client.close_market(symbol, "LONG", live.size, f"BOCHKX{t0}")
    fact = None
    for _ in range(READ_RETRIES):
        time.sleep(READ_PAUSE)
        fact = client.closed_since(symbol, t0, "LONG")
        if fact:
            break
    steps.append(f"✅ закрыто @ {fact.avg_exit:.6g}, итог ${fact.pnl:+.4f} (комиссии)" if fact
                 else "❌ закрытие отправлено, факта closed-pnl нет — проверь вручную")
    left = sides.find(client.positions(), symbol, "LONG")
    steps.append("✅ позиции не осталось" if left is None else f"❌ на бирже осталось {left.size:g}")
    return "\n".join(steps)


CLOCK_GAP_MS = 5_000             # часы сервера и биржи могут расходиться


def _until(read, ready=bool):
    """Перечитывать биржу, пока ответ не станет таким, какой нужен; → последний ответ."""
    got = None
    for _ in range(READ_RETRIES):
        got = read()
        if ready(got):
            break
        time.sleep(READ_PAUSE)
    return got


def sides_check(symbol: str, client: BybitClient) -> str:
    """Проверка двух сторон минимальными лотами: лонг и шорт одной монеты вместе, у каждого свой стоп; перенос стопа и закрытие одной
    стороны другую не трогают. Что бы ни случилось, обе позиции в конце закрываются. Стоит несколько центов комиссий."""
    dry_gate()
    mine = {exposure_of(x.partition(":")[0]) for x in my_spots()}
    if exposure_of(symbol) in mine or any(lp.symbol == symbol for lp in client.positions().values()) or client.open_orders(symbol):
        raise ValueError(f"по {symbol} есть позиция, ордера или сделка бота — выбери другую монету")
    steps, good, t0 = [], False, _now_ms()
    try:
        good = _sides_steps(symbol, client, steps, t0)
    except Exception as e:
        steps.append(f"❌ сбой: {str(e)[:200]}")
    for lp in [x for x in client.positions().values() if x.symbol == symbol]:
        client.close_market(symbol, lp.direction, lp.size, f"BOCHKZ{lp.direction[0]}{t0}")
        steps.append(f"❌ {lp.direction} пришлось закрывать отдельно")
    left = _until(lambda: [x for x in client.positions().values() if x.symbol == symbol], lambda x: not x)
    steps.append("✅ позиций не осталось" if not left else "❌ позиция осталась — закрой вручную в приложении")
    if client.set_sides(symbol, sides.allowed()) != sides.allowed():
        steps.append(f"⚠️ {symbol} осталась в режиме двух сторон — если sides не включишь, верни «одностороннюю» в приложении")
    if good and not left:
        journal.account_set(sides.CHECKED, datetime.now(timezone.utc).isoformat(timespec="minutes"))
        steps.append("Проверка пройдена. Включить — /breakout real sides on confirm")
    return "\n".join([f"🧪 две стороны на {symbol}"] + steps)


def _sides_steps(symbol: str, client: BybitClient, steps: list[str], t0: int) -> bool:
    """Шаги проверки; → все ли сошлись."""
    marks: list[bool] = []

    def note(ok: bool, text: str) -> None:
        marks.append(bool(ok))
        steps.append(f"{'✅' if ok else '❌'} {text}")
    note(client.set_sides(symbol, True), "биржа дала монете две стороны")
    if not marks[-1]:
        return False
    inst, price = client.instrument(symbol), client.last_price(symbol)
    qty = max(inst.min_qty, round_to_step(1.2 * inst.min_notional / price, inst.qty_step, up=True))
    client.set_leverage(symbol, REAL_LEVERAGE)
    side_of = lambda way: sides.find(client.positions(), symbol, way)
    stops = {"LONG": 0.95 * price, "SHORT": 1.05 * price}
    for way, stop in stops.items():
        client.open_market(symbol, way, qty, stop, "LastPrice", f"BOCHK{way[0]}{t0}")
    for way in stops:
        got = _until(lambda way=way: side_of(way))
        note(got is not None and got.direction == way and got.stop is not None, f"{way}: {got.size:g} @ {got.avg_price:.6g}, стоп {got.stop}" if got else f"{way}: позиции нет")
    before = side_of("LONG")
    client.set_stop(symbol, "SHORT", 1.04 * price, "LastPrice")
    moved, kept = side_of("SHORT"), side_of("LONG")
    note(moved and moved.stop and moved.stop < 1.045 * price and kept and before and kept.stop == before.stop, "стоп шорта перенесён, стоп лонга на месте")
    client.close_market(symbol, "LONG", qty, f"BOCHKXL{t0}")
    gone = _until(lambda: side_of("LONG"), lambda x: x is None)
    note(gone is None and side_of("SHORT") is not None, "лонг закрыт, шорт остался")
    client.close_market(symbol, "SHORT", qty, f"BOCHKXS{t0}")
    note(_until(lambda: side_of("SHORT"), lambda x: x is None) is None, "шорт закрыт")
    for way in stops:
        fact = _until(lambda way=way: client.closed_since(symbol, t0 - CLOCK_GAP_MS, way))
        note(fact is not None and abs(fact.qty - qty) < inst.qty_step / 2, f"факт {way}: ${fact.pnl:+.4f}" if fact else f"факта {way} нет")
    fills = client.executions(symbol, t0 - CLOCK_GAP_MS)
    opened = sum(e.qty for e in fills if e.opens)
    steps.append(f"ℹ️ исполнений {len(fills)}, открывающих по отметке биржи {opened:g} из {2 * qty:g}")
    return all(marks)


def trade_mode() -> str | None:
    import importlib
    return getattr(importlib.import_module("core.config"), "TRADE_MODE", None)


def dry_gate() -> None:
    """Бот в TRADE_MODE=DRY_RUN — никаких ордеров, даже проверочных (аудит Qwen 25.11)."""
    from core.config import IS_DRY_RUN
    if IS_DRY_RUN:
        raise ValueError("бот запущен в TRADE_MODE=DRY_RUN — проверочные ордера на биржу не отправляются")


def reset_kill(client: BybitClient) -> str:
    """Сброс автостопа (и новый старт REAL — также после ввода / вывода денег): только без открытых ног и позиций."""
    legs = [p.symbol for m in MODULES for p in journal.load_real(m, LIVE)] + sorted(grid_real.busy_symbols())
    if journal.account_get("kill_pending") or (legs and not journal.account_get("kill_hold")):
        raise ValueError(f"есть незакрытые REAL-ноги ({', '.join(legs) or 'автостоп в процессе'}) — сброс после закрытия")
    equity = client.equity()                 # мягкий автостоп (вариант B): сброс и при открытых ногах — они ведутся дальше
    journal.account_set_many({"killed": "", "kill_hold": "", "kill_close": "", "halt": "",
                              "start_equity": f"{equity:.2f}",
                              "started_at": datetime.now(timezone.utc).isoformat(timespec="minutes"),
                              "nav_equity": f"{equity:.4f}", "nav_ts": str(_now_ms()), "nav_index": "1.00000000",
                              "nav_peak": "1.00000000"})
    return f"Автостоп сброшен, новый старт REAL ${equity:,.2f} (максимум — с нуля). Модули включаются вручную."


def drop_leg(symbol: str, client: BybitClient) -> str:
    """Нога висит без позиции и без факта закрытия (например, бот стоял > 7 дней — окно closed-pnl Bybit ушло):
    владелец снимает её вручную; только если на бирже по символу ничего нет (аудит GLM 25.11)."""
    legs = [p for m in MODULES for p in journal.load_real(m, LIVE) if p.symbol == symbol]
    if not legs:
        raise ValueError(f"живой REAL-ноги {symbol} в журнале нет")
    if any(sides.find(client.positions(), symbol, p.direction) for p in legs):
        raise ValueError(f"по {symbol} на бирже есть позиция — снимать нельзя, сверка разберёт сама")
    for p in legs:
        if spot_leg.is_spot(p) and p.real_qty and client.coin_balance(symbol) >= 0.01 * p.real_qty:
            raise ValueError(f"{symbol}: монета на споте ещё есть — снимать нельзя")
        p.real_status = "closed"
        p.real_note = "; ".join(x for x in (p.real_note, "снято владельцем: позиции нет, факт закрытия не найден") if x)
        journal.save_position(p)
    return f"{symbol}: нога снята из журнала ({len(legs)}); итог по бирже неизвестен — посмотри историю Bybit."


REMIND_MS = 6 * HOUR_MS


def reminder() -> str | None:
    """Состояние, которое ждёт владельца (автостоп, остановка до сверки, сбой проверки): напоминание раз в 6 ч —
    первая тревога могла не дойти (аудит GLM 25.11)."""
    states = [(k, t) for k, t in (("killed", "автостоп REAL — /breakout real reset"),
                                  ("kill_hold", "автостоп входов — /breakout real closeall confirm | reset"),
                                  ("halt", "остановка до ручной сверки — /breakout real resume"),
                                  ("guard_failed", "автостоп не проверяется (сбой API)")) if journal.account_get(k)]
    if not states or _now_ms() - int(journal.account_get("remind_ts") or 0) < REMIND_MS:
        return None
    journal.account_set("remind_ts", str(_now_ms()))
    return "⏰ BREAKOUT REAL ждёт решения: " + "; ".join(f"{t} (с {journal.account_get(k)})" for k, t in states)


def resume() -> str:
    """Снять остановку «ручная сверка» (направление на бирже не совпало с журналом) после проверки владельцем."""
    why = journal.account_get("halt")
    if not why:
        return "Остановки нет — новые входы REAL идут по своим правилам."
    journal.account_set("halt", "")
    return f"Остановка снята ({why}). Новые входы REAL — по правилам модулей."


def silence_text(cfg: ModuleConfig, book: dict[str, str]) -> str:
    """Почему модуль с пределом дней спада сейчас не берёт новых сделок REAL; пусто — берёт. book: день → состояние BTC."""
    days = sorted(book)
    if cfg.max_regime_days is None or not days:
        return ""
    now, why, run = book[days[-1]], [], regime_run_days(book, days[-1])
    if now != "BEAR":
        why.append(f"BTC сейчас {now}, а вход — только в спаде")
    elif run > cfg.max_regime_days:
        why.append(f"спад BTC идёт {run}-й день, вход — только в первые {cfg.max_regime_days}: нужен новый спад")
    bull = max((d for d in days if book[d] == "BULL"), default=None)
    if cfg.real_bull_days_min is not None and bull is not None:
        first = date.fromisoformat(bull) + timedelta(days=cfg.real_bull_days_min + 2)
        if first > date.fromisoformat(days[-1]) + timedelta(days=1):
            why.append(f"после роста BTC нужно больше {cfg.real_bull_days_min} дней — это с {first:%d.%m.%Y}")
    return "; ".join(why)


def note_market(cfg: ModuleConfig, markets: dict[str, dict[str, str]]) -> None:
    """Запомнить для статуса, почему модуль молчит (раз в цикл модуля)."""
    if cfg.real_candidate and cfg.max_regime_days is not None:
        journal.account_set(f"silence:{cfg.name}", silence_text(cfg, markets[cfg.market_symbol]))


def cross_text(cfg: ModuleConfig, view: SymbolView) -> str:
    """Что с золотым крестом (447): сколько до него, идёт ли сделка."""
    gap = golden_gap(view)
    if gap is None:
        return f"{view.symbol}: мало истории для средних"
    if gap <= 0:
        return f"ждёт золотого креста {view.symbol} — EMA9 дня ниже EMA26 на {abs(gap):.1%}"
    held = bool(journal.load_positions(cfg.name, ("open", "pending")))
    return f"EMA9 дня {view.symbol} выше EMA26 на {gap:.1%} — " + ("сделка идёт до обратного креста" if held else "крест уже был, ждёт следующего")


def note_cross(cfg: ModuleConfig, views: dict[str, SymbolView]) -> None:
    """Запомнить для статуса, что сейчас с крестом (раз в цикл модуля, после входов и выходов)."""
    view = views.get(cfg.market_symbol)
    if cfg.strategy == "gold_btc" and view is not None:
        journal.account_set(f"silence:{cfg.name}", cross_text(cfg, view))


def note_dip(cfg: ModuleConfig, views: dict[str, SymbolView], ranks: dict[str, int], top: int = 10) -> None:
    """Запомнить для статуса, кто из самых торгуемых акций ближе всех к покупке (452; раз в цикл модуля)."""
    if cfg.strategy != "rsi2":
        return
    line = [s for s in sorted(ranks, key=ranks.get) if ranks[s] <= top]
    low = min(((x, s) for s in line if (x := rsi2(views[s], len(views[s].bars) - 1)) is not None), default=None)
    text = (f"ждёт отката у {' '.join(line)}; ближе всех {low[1]} — RSI {low[0]:.0f}, покупка ниже {RSI2_LOW:.0f}" if low
            else "список самых торгуемых акций не посчитан — новых покупок нет")
    journal.account_set(f"silence:{cfg.name}", text)


def note_strong(cfg: ModuleConfig, views: dict[str, SymbolView], ranks: dict[str, int], market: str | None) -> None:
    """Запомнить для статуса, кто из первых по обороту сильнее всех (453; раз в цикл модуля)."""
    if cfg.strategy != "strong":
        return
    found = [(x, s) for s in ranks if (x := rsi2(views[s], len(views[s].bars) - 1)) is not None]
    if market not in cfg.long_regimes:
        text = "ждёт рынка: торгует, только пока BTC глубоко внизу"
    elif not found:
        text = "список первых монет по обороту не собран — новых покупок нет"
    else:
        high = max(found)
        text = f"ждёт резкого роста у первых {len(ranks)} монет по обороту; сильнее всех {high[1]} — RSI {high[0]:.0f}, покупка выше {STRONG_RSI:.0f}"
    journal.account_set(f"silence:{cfg.name}", text)


def module_line(cfg: ModuleConfig) -> str:
    state, why = journal.get_state(cfg.name), journal.account_get(f"silence:{cfg.name}")
    now = why if why and cfg.strategy in ("gold_btc", "rsi2", "strong") else f"сейчас ждёт — {why}" if why else f"рынок {state.last_regime or '—'}"
    return f"  🟢 {cfg.name}: {now}{breakdown_progress(cfg)}"


def switched() -> tuple[list[ModuleConfig], list[str]]:
    """Модули, которые торгуют на деньги, и подписи выключенных (сетка с открытой сессией — не выключена)."""
    ready = [c for c in MODULES.values() if c.real_candidate]
    on = [c for c in ready if journal.get_state(c.name).real]
    off = [c.name.removeprefix("BREAKOUT_") + (breakdown_progress(c) if recent_real_r(c) else "") for c in ready if c not in on]
    return on, off + [f"сетка {m.removeprefix('BREAKOUT_')}" for m in GRID_REAL if not grid_real.shown(m)]


def status_text(client: BybitClient | None) -> str:
    start = journal.account_get("start_equity")
    on, off = switched()
    grids = sum(grid_real.shown(m) for m in GRID_REAL)
    lines = ["💰 <b>BREAKOUT REAL</b>", f"<b>Торгуют на деньги: {len(on) + grids}</b>", *(module_line(c) for c in on),
             *grid_real.status_lines(only_shown=True), f"<b>Выключены</b> (денег не тратят): {', '.join(off) or 'нет'}", ""]
    if journal.account_get("killed"):
        lines.append(f"  🚨 автостоп {journal.account_get('killed')} — /breakout real reset")
    if journal.account_get("kill_hold"):
        lines.append(f"  🚨 автостоп входов {journal.account_get('kill_hold')}: ноги держат стопы; при "
                     f"{100 * REAL_KILL_HARD:.0f}% — закрытие всего; /breakout real closeall confirm | reset")
    if start:
        eq = None
        try:
            eq = client.equity() if client else None
        except Exception as e:
            lines.append(f"  капитал не прочитан: {e}")
        index, peak = float(journal.account_get("nav_index") or 1.0), float(journal.account_get("nav_peak") or 1.0)
        lines.append(f"  старт REAL ${float(start):,.2f} ({journal.account_get('started_at')})"
                     + (f" | сейчас ${eq:,.2f}" if eq else "")
                     + f" | доходность без ввода и вывода денег {100 * (index - 1):+.1f}%, просадка от максимума {100 * (1 - index / peak):.1f}% "
                       f"(автостоп при {100 * REAL_KILL_DRAWDOWN:.0f}%)")
    for m in MODULES:
        gap = execution_gap(m)
        if gap:
            lines.append(f"  {m}: {gap}")
        for p in journal.load_real(m, LIVE):
            lines.append(f"  {p.direction} {p.symbol} {p.real_qty or 0:g} @ {p.real_entry or 0:.6g} | стоп "
                         f"{p.real_stop or 0:.6g} | {p.real_status}")
    lines += [sides.status_line(), spot_leg.status_line()]
    if journal.account_get("halt"):
        lines.append(f"  🚨 остановка до ручной сверки: {journal.account_get('halt')} — /breakout real resume")
    if journal.account_get("guard_failed"):
        lines.append(f"  ⚠️ автостоп не проверен с {journal.account_get('guard_failed')} — новые входы ждут")
    from breakout.universe import not_coins_line
    lines.append(not_coins_line())
    beat = journal.account_get("heartbeat")
    age = (datetime.now(timezone.utc) - datetime.fromisoformat(beat)).total_seconds() / 60 if beat else None
    lines.append(f"  цикл BREAKOUT: последний шаг {age:.0f} мин назад" if age is not None else "  цикл BREAKOUT: —")
    lines.append("    норма — до 2 мин; во время прогона модулей (00:02, 21:40 UTC, после рестарта) — до 30 мин; "
                 "дольше — поток стоит, перезапуск" if age is None or age > 2 else "")
    return "\n".join(x for x in lines if x)


def execution_gap(module: str) -> str | None:
    """Исполнение REAL против модели по закрытым ногам: R биржи (closedPnl / объём × риск модели) минус R модели."""
    rows = [(p.real_pnl / (p.real_qty * p.risk), p.r_net) for p in journal.load_real(module, ("closed",))
            if p.status == "closed" and p.real_pnl is not None and p.real_qty and p.risk and p.r_net is not None]
    if not rows:
        return None
    real_r = sum(r for r, _ in rows) / len(rows)
    model_r = sum(m for _, m in rows) / len(rows)
    return f"исполнение: R биржи {real_r:+.2f} против R модели {model_r:+.2f} (разница {real_r - model_r:+.2f}, n {len(rows)})"
