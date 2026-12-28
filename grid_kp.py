"""
REAL-сетка K+ (вид «KP» в grid_real; модель — DRY BREAKOUT_LONG_GRID_KPLUS, breakout/long_grid.py; раунды 217 / 321 / 322;
владелец 14.12: «3. ок», вариант (а) — мелкие части до минимума).

Сделка: база по рынку, докупки через 0.5 ATRд от цены базы (6 частей, веса 1.6^i), тейк сессии модели (take × ATRд) от средней биржи
(reduce-only на всю позицию), стоп позиции min(4 ATRд, 60%) от цены базы; тейк → новая сделка с открытия следующего часа
после исполнения тейка (как модель — бары часа); стоп закрывает сессию; срок — 168 ч от старта модели.
Размер — как модель: худший случай сделки = 1R = budget × капитал на старте, объём ≤ nav_cap × капитала. Часть меньше
минимума биржи — до минимума; худший случай с поднятыми частями > 1.1R → сессия не стартует.
На бирже стоит только СЛЕДУЮЩАЯ докупка (322: так считается риск; все сразу — худший случай до 32% счёта при обвале).
Риск сессии для общего лимита (risk_pool) = исполненное до стопа + следующая докупка до стопа; risk_filled / risk_next
обновляются каждой сверкой. Риск-менеджер может отменить докупки («заморозка»): следующая докупка снимается, после
ближайшего тейка сессия заканчивается.
Чистые функции — здесь; ордера, исполнения и состояние — общие с A7 в grid_real.
"""
from __future__ import annotations

import math
from typing import TYPE_CHECKING

from breakout.config import LONG_GRIDS, GridRealConfig, LongGridConfig
from breakout.exchange import Instrument, LivePosition, round_to_step, sized_qty

if TYPE_CHECKING:
    from breakout.grid_real import GridBook, ModelStart, OrderSpec, RealGrid
    from breakout.real import RealReport

HOUR = 3_600_000
WORST_MAX = 1.1                       # худший случай с частями, поднятыми до минимума биржи, ≤ 1.1R (владелец 14.12)
FEE = 0.001                           # на сторону, как модель
FILLED = 0.999


def model_cfg(model: str) -> LongGridConfig:
    if model not in LONG_GRIDS:
        raise ValueError(f"grid_kp: {model} нет в LONG_GRIDS")
    return LONG_GRIDS[model]


def weights(lg: LongGridConfig) -> list[float]:
    raw = [lg.mult ** i for i in range(lg.parts)]
    return [x / sum(raw) for x in raw]


def stop_frac(lg: LongGridConfig, a: float) -> float:
    return min(lg.stop_atr * a, lg.stop_cap)


def level_frac(lg: LongGridConfig, a: float, i: int) -> float:
    """Уровень части i в долях цены базы сделки (i = 0 — база)."""
    return 1 - lg.step_atr * a * i


def plan_usd(lg: LongGridConfig, a: float, risk_usd: float, cap_usd: float) -> list[float]:
    """$ частей сделки по модели (long_grid.new_deal): худший случай = 1R, объём ≤ cap_usd."""
    sf, w = stop_frac(lg, a), weights(lg)
    worst = sum(wi * ((x - (1 - sf)) / x + 2 * FEE) for wi, x in
                ((wi, level_frac(lg, a, i)) for i, wi in enumerate(w)) if x > 1 - sf)
    total = min(risk_usd / worst, cap_usd)
    return [wi * total for wi in w]


def qty_of(inst: Instrument, price: float, usd: float) -> float:
    """Монет на $ части у цены уровня; меньше минимума биржи — минимум (вариант а)."""
    if price <= 0 or usd <= 0:
        raise ValueError(f"grid_kp: цена {price} / сумма {usd} должны быть > 0")
    return sized_qty(inst, price, usd / price, math.inf)[0]


def worst_cash(lg: LongGridConfig, a: float, parts: list[float], base: float, inst: Instrument) -> float:
    """Худший случай сделки в $ с реальными объёмами (лот, минимум): все части выше стопа исполнены, выход по стопу."""
    stop = base * (1 - stop_frac(lg, a))
    out = 0.0
    for i, usd in enumerate(parts):
        x = base * level_frac(lg, a, i)
        if x > stop:
            q = qty_of(inst, x, usd)
            out += q * (x - stop) + 2 * FEE * q * x
    return out


def model_starts(cfg: GridRealConfig, now: int) -> list["ModelStart"]:
    from breakout import long_grid
    from breakout.grid_real import ModelStart
    lg = model_cfg(cfg.model)
    out = []
    for s in long_grid.load_state(lg).sessions:
        if s.end is None and s.start <= now <= s.start + cfg.start_late_ms and (cfg.symbols is None or s.sym in cfg.symbols):
            out.append(ModelStart(f"P{s.sym}{s.start}", s.sym, s.start, s.start + lg.hours * HOUR, atr_pct=s.atr, take=s.take))
    return sorted(out, key=lambda m: m.ref)


def size(cfg: GridRealConfig, st: "ModelStart", inst: Instrument, price: float, equity: float,
         book: "GridBook", now: int) -> "RealGrid | str":
    from breakout.grid_real import RealGrid
    lg, a = model_cfg(cfg.model), st.atr_pct
    if not 0 < a < 1:
        return f"ATRд модели {a} вне (0; 1)"
    risk = cfg.budget * equity
    parts = plan_usd(lg, a, risk, cfg.nav_cap * equity)
    worst = worst_cash(lg, a, parts, price, inst)
    if worst > WORST_MAX * risk:
        return (f"части до минимума биржи: худший случай ${worst:.2f} > {WORST_MAX:g}R (${WORST_MAX * risk:.2f}) — "
                f"пропуск")
    sf = stop_frac(lg, a)
    first_two = sum(qty_of(inst, price * level_frac(lg, a, i), parts[i]) * price * level_frac(lg, a, i) for i in (0, 1))
    raised = [i for i, usd in enumerate(parts) if qty_of(inst, price * level_frac(lg, a, i), usd)
              * price * level_frac(lg, a, i) > usd * 1.0001]
    s = RealGrid(book.next_id, "KP", cfg.model, st.ref, st.symbol, "LONG", now, st.end_ts, price, price * (1 - sf), 0.0,
                 lg.step_atr * a, risk, worst, notional=first_two,
                 note=f"ATRд {a:.1%}, тейк {st.take * a:.1%}, 1R ${risk:.2f}, части ${' / '.join(f'{x:.2f}' for x in parts)}"
                      + (f"; до минимума биржи — части {', '.join(str(i + 1) for i in raised)}" if raised else ""))
    s.atr_pct, s.stop_frac, s.parts, s.take_atr = a, sf, parts, st.take
    s.risk_next = first_two * sf + 2 * FEE * first_two                     # база + первая докупка — до первой сверки
    return s


def deal_levels(s: "RealGrid") -> list[float]:
    lg = model_cfg(s.model)
    return [s.first * level_frac(lg, s.atr_pct, i) for i in range(lg.parts)]


def overfilled(s: "RealGrid", here: LivePosition, inst: Instrument) -> str | None:
    """kpguard 17.12: позиция больше плана сделки (база + уровни выше стопа) или уровень исполнен сверх объёма → причина."""
    levels, stop = deal_levels(s), s.stop_px
    plan, tol = qty_of(inst, levels[0], s.parts[0]), inst.qty_step
    for i, x in enumerate(levels[1:], start=1):
        if x <= stop:
            break
        target = qty_of(inst, x, s.parts[i])
        plan += target
        got = filled_of(s, f"d{s.deal}s{i}")
        if got > target * 1.05 + tol:
            return f"уровень {i} исполнен {got:g} при объёме {target:g}"
    if here.size > plan * 1.02 + tol:
        return f"позиция {here.size:g} больше плана сделки {plan:g}"
    return None


def filled_of(s: "RealGrid", tag: str) -> float:
    return sum(o.filled for o in s.orders.values() if o.tag == tag)


def want(s: "RealGrid", here: LivePosition | None, inst: Instrument) -> dict[str, "OrderSpec"]:
    """Нужные лимитки K+: следующая недобранная докупка текущей сделки (если не заморожено) и тейк на всю позицию."""
    from breakout.grid_real import OrderSpec
    if here is None or s.first <= 0:
        return {}
    out: dict[str, OrderSpec] = {}
    stop = s.stop_px
    if not s.frozen:
        levels = deal_levels(s)
        plan = qty_of(inst, levels[0], s.parts[0])                       # база сделки
        for i, x in enumerate(levels[1:], start=1):
            if x <= stop:
                break
            tag = f"d{s.deal}s{i}"
            target = qty_of(inst, x, s.parts[i])
            plan += target
            if here.size >= plan - inst.qty_step / 2:                     # уровень уже в позиции (kpfix 16.12)
                continue
            left = min(target - filled_of(s, tag), plan - here.size)      # выше плана позицию не выводим
            left = round_to_step(left + inst.qty_step / 2, inst.qty_step, up=False)  # kpfloat: 27.1999… → 27.2
            if left <= (1 - FILLED) * target:
                continue
            qty = sized_qty(inst, x, left, 1.0)[0]
            if qty > 0:
                out[tag] = OrderSpec(tag, "Buy", x, qty, False)
            break                                                          # только следующая
    tp = f"d{s.deal}tp"
    out[tp] = OrderSpec(tp, "Sell", here.avg_price * (1 + s.take_atr * s.atr_pct), here.size, True)
    return out


def update_risk(s: "RealGrid", here: LivePosition | None, wanted: dict[str, "OrderSpec"]) -> None:
    """Риск сессии для общего лимита и номинал для потолка счёта: позиция до стопа + следующая докупка до стопа."""
    stop = s.stop_px
    s.risk_filled = here.size * max(0.0, here.avg_price - stop) + 2 * FEE * here.size * here.avg_price if here else 0.0
    buys = [o for o in wanted.values() if o.side == "Buy"]
    s.risk_next = sum(o.qty * max(0.0, o.price - stop) + 2 * FEE * o.qty * o.price for o in buys)
    s.notional = (here.size * here.avg_price if here else 0.0) + sum(o.qty * o.price for o in buys)


def exit_reason(s: "RealGrid", price: float, stopped: bool, now: int) -> str | None:
    if stopped or (s.first > 0 and price <= s.stop_px):
        return "STOP"
    return "TIME" if now >= s.end_ts else None


def next_deal_ts(exec_ts: int) -> int:
    """Новая сделка — с открытия часа, следующего за исполнением тейка (модель — по закрытым часовым барам)."""
    return (exec_ts // HOUR + 1) * HOUR


def weakest(sessions: list["RealGrid"]) -> "RealGrid | None":
    """Кого замораживать: живые K+ со стоящей докупкой; глубже в сетке (больше исполненный риск — хуже итог «сейчас»,
    как «наименьший итог в R» модели 322), затем меньший итог по бирже, затем более поздний старт."""
    live = [s for s in sessions if s.kind == "KP" and s.status == "open" and not s.frozen and s.risk_next > 0]
    return min(live, key=lambda s: (-s.risk_filled / max(s.unit, 1e-9), s.pnl, -s.start_ts)) if live else None


def freeze(s: "RealGrid", client, report: "RealReport") -> None:
    """Отмена докупок сессии: снять стоящие покупки (тейк остаётся); новых докупок нет, после тейка — конец сессии."""
    from breakout.grid_real import prefix
    s.frozen, s.risk_next = True, 0.0
    if client is not None:
        resting = client.open_orders(s.symbol)
        for link, o in s.orders.items():
            if link in resting and link.startswith(prefix(s)) and o.side == "Buy" and not o.reduce:
                client.cancel_order(s.symbol, link)
    report.lines.append(f"🟠 сетка K+ {s.symbol}: докупки отменены риск-менеджером (потолок риска счёта); "
                        f"сессия закончится на ближайшем тейке")
