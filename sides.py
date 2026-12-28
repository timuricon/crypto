"""
Лонг и шорт на одной монете (владелец 26.12: «почему одну сторону терять?» — на том же счёте, без второго).

Режим позиций Bybit у каждой монеты свой: одна позиция или две стороны (лонг и шорт отдельно). Меняется он, только пока по монете нет
ни позиций, ни ордеров, поэтому переход постепенный: перед входом в свободную монету бот просит для неё две стороны, а старые сделки
доживают в прежнем режиме — такая монета занята целиком.
Место — занятое на бирже: «EDEN» (вся монета) или «EDEN:SHORT» (одна сторона). Так же подписаны позиции в BybitClient.positions().
Две позиции в одну сторону по одному активу не открываются никогда.
Выключатель — /breakout real sides on | off; пока его не трогали, всё как раньше: одна монета — одна позиция.
"""
from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import TYPE_CHECKING

from breakout import journal
from breakout.engine import exposure_of

if TYPE_CHECKING:
    from breakout.exchange import BybitClient, LivePosition

FLAG = "both_sides"               # real_account: нет записи — не включали; "1" — две стороны; "0" — включали и выключили
CHECKED = "both_sides_checked"    # real_account: когда прошла проверка минимальными лотами (real.sides_check)


def allowed() -> bool:
    return journal.account_get(FLAG) == "1"


def used() -> bool:
    """Включали хоть раз: у каких-то монет на бирже может быть две стороны."""
    return journal.account_get(FLAG) is not None


def place(symbol: str, direction: str) -> str:
    return f"{symbol}:{direction}"


def spots(symbol: str, direction: str) -> set[str]:
    """Как может называться на бирже позиция этой монеты и стороны."""
    return {symbol, place(symbol, direction)}


def find(live: "Mapping[str, LivePosition]", symbol: str, direction: str) -> "LivePosition | None":
    """Позиция монеты в эту сторону; у монеты с одной позицией — та, какая есть (сторону сверяет вызывающий)."""
    return live.get(symbol) or live.get(place(symbol, direction))


def rival(symbol: str, direction: str, busy: Iterable[str]) -> str | None:
    """Занятое место, которое мешает новой сделке; None — не мешает ничего."""
    both = allowed()
    for spot in busy:
        name, _, side = spot.partition(":")
        if exposure_of(name) == exposure_of(symbol) and not (both and side and side != direction):
            return spot
    return None


def prepare(client: "BybitClient", symbol: str, direction: str, busy: Iterable[str]) -> str | None:
    """Перед входом: режим монеты — по выключателю, если биржа ещё даёт его менять. → причина пропуска: у монеты одна позиция,
    а на ней уже работает другая сторона."""
    if not used():
        return None
    two = client.set_sides(symbol, allowed())
    other = next((spot for spot in busy if spot.startswith(f"{symbol}:") and spot != place(symbol, direction)), None)
    return f"монета пока в режиме одной позиции, а на ней уже {other}" if other and not two else None


def switch(on: bool, client: "BybitClient") -> str:
    """Команда владельца."""
    if not on and not used():
        return "Лонг и шорт на одной монете и так выключены."
    if on and not journal.account_get(CHECKED):
        raise ValueError("сначала проверка минимальными лотами: /breakout real sides test XRP confirm (монета — любая без сделок)")
    journal.account_set(FLAG, "1" if on else "0")
    kept = sorted(p for p in client.positions() if ":" not in p)
    if on:
        return ("✅ Лонг и шорт на одной монете разрешены. Монета переходит в новый режим перед первым входом в неё; "
                + (f"{', '.join(kept)} — после закрытия нынешних сделок. " if kept else "")
                + "Две сделки в одну сторону по монете по-прежнему не открываются. Выключить — /breakout real sides off")
    return ("✅ Снова одна монета — одна сторона. Открытые пары доживут до своих выходов, новых не будет; "
            "режим монет на бирже бот вернёт перед следующим входом в каждую.")


def status_line() -> str:
    return f"  лонг и шорт на одной монете: {'можно' if allowed() else 'нельзя'}" if used() else ""
