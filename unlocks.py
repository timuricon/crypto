"""
Календарь разлоков токенов для модуля BREAKOUT_UNLOCK_SHORT (раунды 151 / 151b–d; DRY по решению владельца 18.11).

Календарь пишет scripts/unlock_calendar.py раз в сутки (cron, вечер UTC): клиффы ≥ 1% максимального предложения по
расписаниям DefiLlama emissions за −30…+30 дней от сегодня, символ — по CoinGecko (как шаг 0 раунда 151).
Модуль читает файл: календарь старше CALENDAR_MAX_AGE_MS или его нет — ошибка цикла и без новых входов.
Сигнал (151d): разлок ≥ MIN_SHARE предложения через LEAD_DAYS дней после дня сигнального бара — вход по open дня U−7.
Повтор монеты: был разлок ≥ 1% за DEDUP_DAYS дней до этого — без сделки (как 151b). Несколько строк одной монеты в один
день (разные протоколы / категории) — одно событие с наибольшей долей.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path

CALENDAR_MAX_AGE_MS = 36 * 3_600_000
LEAD_DAYS = 8                  # день разлока U = день сигнального бара + 8 → вход по open U−7
MIN_SHARE = 0.03               # 151d: разлоки ≥ 3% предложения
DEDUP_DAYS = 20                # 151b: повтор монеты за 20 дней — без сделки


@dataclass(frozen=True)
class UnlockEvent:
    coin: str
    day: str                   # день разлока U (UTC)
    share: float               # доля максимального предложения


def load_calendar(path: str, now_ms: int) -> list[UnlockEvent]:
    """События календаря; нет файла или он старый — RuntimeError (день сигнала без календаря не угадываем)."""
    file = Path(path)
    if not file.exists():
        raise RuntimeError(f"разлоки: нет календаря {path} (scripts/unlock_calendar.py по cron)")
    state = json.loads(file.read_text(encoding="utf-8"))
    age_h = (now_ms - int(state["ts"])) / 3_600_000
    if now_ms - int(state["ts"]) > CALENDAR_MAX_AGE_MS:
        raise RuntimeError(f"разлоки: календарь устарел ({age_h:.0f} ч) — без новых входов")
    return [UnlockEvent(e["coin"], e["day"], float(e["share"])) for e in state["events"]]


def _by_coin_day(events: list[UnlockEvent]) -> dict[tuple[str, str], UnlockEvent]:
    out: dict[tuple[str, str], UnlockEvent] = {}
    for e in events:
        key = (e.coin, e.day)
        if key not in out or e.share > out[key].share:
            out[key] = e
    return out


def signals_on(events: list[UnlockEvent], signal_day: str) -> list[UnlockEvent]:
    """Разлоки ≥ MIN_SHARE в день signal_day + LEAD_DAYS без разлока той же монеты за DEDUP_DAYS дней до него."""
    target = (date.fromisoformat(signal_day) + timedelta(days=LEAD_DAYS)).isoformat()
    since = (date.fromisoformat(target) - timedelta(days=DEDUP_DAYS)).isoformat()
    merged = _by_coin_day(events)
    earlier = {coin for coin, day in merged if since <= day < target}
    return sorted((e for (coin, day), e in merged.items()
                   if day == target and e.share >= MIN_SHARE and coin not in earlier), key=lambda e: e.coin)


def write_calendar(path: str, now_ms: int, events: list[UnlockEvent]) -> None:
    """Атомарная запись календаря (для scripts/unlock_calendar.py)."""
    file = Path(path)
    tmp = file.with_suffix(".tmp")
    rows = [{"coin": e.coin, "day": e.day, "share": round(e.share, 5)} for e in events]
    tmp.write_text(json.dumps({"ts": now_ms, "events": rows}, ensure_ascii=False), encoding="utf-8")
    tmp.replace(file)
