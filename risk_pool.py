"""
Общий лимит открытого риска REAL (раунды 322 / 322b; владелец 14.12: «322 ок, потолок 10%, по направлениям с учётом
компенсации»; «2. ок»). Заменяет простую сумму «риск ног + сетки + чужие ≤ 8%» в real.open_leg.

Риск счёта = max(Л, Ш) + c · min(Л, Ш) + акции + без направления:
  Л / Ш — риск до стопа крипто-лонгов / крипто-шортов (ноги REAL и худший случай REAL-сеток по их направлению);
  акции (токены акций) — отдельно, складываются; чужие позиции на бирже — без компенсации.
Вход: после него риск ≤ пула (8%) — да; иначе ≤ потолка (10%) — только если модуль сильнее какого-то открытого
(порядок PRIORITY; модуль вне списка — слабее всех), иначе пропуск. Превышение отмечается в отчёте.
Без побочных эффектов: функции получают ноги и капитал, решают и объясняют.
"""
from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

POOL = 0.08                       # пул открытого риска счёта (как REAL_OPEN_RISK_MAX)
HARD = 0.10                       # потолок превышения для более сильного модуля (владелец 14.12)
COMPENSATION = 0.5                # c: доля меньшей стороны крипто; 322b решит 0 или 0.5
PRIORITY = ("BREAKOUT_YOUNG_SHORT_4H", "BREAKOUT_CRYPTO_4H", "BREAKOUT_STOCK")   # сильнее → слабее (322)


@dataclass(frozen=True)
class Leg:
    module: str
    asset: str                    # crypto | stock
    side: int                     # +1 лонг, −1 шорт, 0 — неизвестно (чужая позиция)
    risk: float                   # $ до стопа (у сетки — худший случай)

    def __post_init__(self) -> None:
        if self.asset not in ("crypto", "stock"):
            raise ValueError(f"risk_pool: актив {self.asset!r} — нужен crypto или stock")
        if self.side not in (-1, 0, 1) or self.risk < 0:
            raise ValueError(f"risk_pool: сторона {self.side} / риск {self.risk} недопустимы")


@dataclass(frozen=True)
class Verdict:
    ok: bool
    note: str                     # причина пропуска или пометка о превышении; "" — обычный вход
    risk_after: float             # риск счёта после входа, $


def rank(module: str) -> int:
    return PRIORITY.index(module) if module in PRIORITY else len(PRIORITY)


def account_risk(legs: Iterable[Leg], c: float | None = None) -> float:
    c = COMPENSATION if c is None else c
    if not 0.0 <= c <= 1.0:
        raise ValueError(f"risk_pool: компенсация c = {c} вне [0; 1]")
    lg = sh = other = 0.0
    for x in legs:
        if x.asset == "stock" or x.side == 0:
            other += x.risk
        elif x.side > 0:
            lg += x.risk
        else:
            sh += x.risk
    return max(lg, sh) + c * min(lg, sh) + other


def admit(legs: list[Leg], new: Leg, equity: float, pool_pct: float = POOL, hard_pct: float | None = None,
          c: float | None = None) -> Verdict:
    """hard_pct / c не заданы — берутся HARD / COMPENSATION модуля в момент вызова."""
    if equity <= 0:
        raise ValueError(f"risk_pool: капитал {equity} ≤ 0")
    hard_pct = HARD if hard_pct is None else hard_pct
    c = COMPENSATION if c is None else c
    after = account_risk([*legs, new], c)
    pool, hard = pool_pct * equity, max(hard_pct, pool_pct) * equity
    head = f"риск счёта ${after:.2f} (направления, c = {c:g})"
    if after <= pool:
        return Verdict(True, "", after)
    weaker = sorted({x.module for x in legs if rank(x.module) > rank(new.module)})
    if after <= hard and weaker:
        return Verdict(True, f"превышение пула: {head} > {100 * pool_pct:.0f}%, ≤ {100 * hard_pct:.0f}% — модуль сильнее "
                             f"открытых ({', '.join(weaker)})", after)
    why = f"> {100 * hard_pct:.0f}%" if after > hard else f"> {100 * pool_pct:.0f}%, а более слабых открытых нет"
    return Verdict(False, f"потолок открытого риска счёта: {head} {why} капитала ${equity:.2f}", after)
