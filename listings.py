"""
Листинги на крупных биржах для модуля BREAKOUT_LISTING_SHORT (раунды 150 / 150c / 150e; DRY по решению владельца 17.11).

Раз в сутки (цикл модуля после 00:02 UTC) берутся списки рынков:
  Binance — спот, пары к USDT в статусе TRADING (как первая свеча спота в раунде 150);
  OKX — спот, пары к USDT в состоянии live (listTime раунда 150);
  Upbit — рынки KRW-… (первая свеча KRW раунда 150).
Новая база против снимка прошлого цикла → событие «листинг вчера» (день L = вчера по UTC). Событие не пишется, если
снимок старше SNAPSHOT_MAX_AGE_MS (бот стоял — день листинга неизвестен) или его нет (первый запуск). Биржа не ответила —
снимок не меняется, причина — в ошибки цикла. Стейблкоины и обёртки (universe.STABLE_OR_WRAPPED) не события.
Повтор монеты в пределах DEDUP_DAYS дней (на любой из бирж) — только первое событие (как 150e).
Состояние — JSON-файл: снимки по биржам и события за последние KEEP_DAYS дней. Повторный цикл в тот же день событий не
теряет: сигналы берутся из сохранённых событий дня, а не из разницы снимков.
"""
from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

DAY_MS = 86_400_000
SNAPSHOT_MAX_AGE_MS = 36 * 3_600_000
DEDUP_DAYS = 10
KEEP_DAYS = 60
TIMEOUT_S = 20.0

Fetcher = Callable[[], set[str]]


@dataclass(frozen=True)
class ListingEvent:
    coin: str
    exchange: str
    day: str                       # день листинга L (UTC)


def _get_json(url: str, params: dict | None = None):
    import requests
    resp = requests.get(url, params=params or {}, timeout=TIMEOUT_S)
    resp.raise_for_status()
    return resp.json()


def fetch_binance() -> set[str]:
    data = _get_json("https://api.binance.com/api/v3/exchangeInfo", {"permissions": "SPOT"})
    return {s["baseAsset"] for s in data["symbols"] if s.get("status") == "TRADING" and s.get("quoteAsset") == "USDT"}


def fetch_okx() -> set[str]:
    data = _get_json("https://www.okx.com/api/v5/public/instruments", {"instType": "SPOT"})
    if str(data.get("code")) != "0":
        raise RuntimeError(f"OKX: {data.get('msg')}")
    return {i["baseCcy"] for i in data["data"] if i.get("quoteCcy") == "USDT" and i.get("state") == "live"}


def fetch_upbit() -> set[str]:
    data = _get_json("https://api.upbit.com/v1/market/all")
    return {m["market"][4:] for m in data if str(m.get("market", "")).startswith("KRW-")}


FETCHERS: dict[str, Fetcher] = {"Binance": fetch_binance, "OKX": fetch_okx, "Upbit": fetch_upbit}


def day_of(ts_ms: int) -> str:
    return datetime.fromtimestamp(ts_ms / 1000, tz=timezone.utc).date().isoformat()


def new_events(prev: dict | None, current: set[str], now_ms: int, exchange: str,
               excluded: frozenset[str]) -> list[ListingEvent]:
    """Новые базы против прошлого снимка → события дня «вчера»; нет снимка или он старый — событий нет."""
    if prev is None or now_ms - int(prev["ts"]) > SNAPSHOT_MAX_AGE_MS:
        return []
    listed = day_of(now_ms - DAY_MS)
    return [ListingEvent(c, exchange, listed) for c in sorted(current - set(prev["bases"])) if c not in excluded]


def _read(path: Path) -> dict:
    if not path.exists():
        return {"snapshots": {}, "events": []}
    return json.loads(path.read_text(encoding="utf-8"))


def _write(path: Path, state: dict) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)


def refresh(path: str, now_ms: int, fetchers: dict[str, Fetcher] | None = None,
            excluded: frozenset[str] = frozenset()) -> list[str]:
    """Обновить снимки и события в файле path; → ошибки бирж (текстом)."""
    file = Path(path)
    state = _read(file)
    errors = []
    events = [ListingEvent(**e) for e in state["events"]]
    for exchange, fetch in (fetchers or FETCHERS).items():
        try:
            current = fetch()
        except Exception as e:                          # биржа не ответила — снимок прежний
            errors.append(f"листинги {exchange}: список рынков не получен ({str(e)[:120]})")
            continue
        if not current:
            errors.append(f"листинги {exchange}: пустой список рынков — снимок не обновлён")
            continue
        prev = state["snapshots"].get(exchange)
        known = {(e.coin, e.exchange, e.day) for e in events}
        events += [e for e in new_events(prev, current, now_ms, exchange, excluded)
                   if (e.coin, e.exchange, e.day) not in known]
        state["snapshots"][exchange] = {"ts": now_ms, "bases": sorted(current)}
    oldest = day_of(now_ms - KEEP_DAYS * DAY_MS)
    state["events"] = [asdict(e) for e in events if e.day >= oldest]
    _write(file, state)
    return errors


def stored_events(path: str) -> list[ListingEvent]:
    return [ListingEvent(**e) for e in _read(Path(path))["events"]]


def first_events_on(events: list[ListingEvent], day: str) -> list[ListingEvent]:
    """События дня day без повторов: монета с событием за DEDUP_DAYS дней до day (или раньше в тот же день) — пропуск."""
    since = (date.fromisoformat(day) - timedelta(days=DEDUP_DAYS)).isoformat()
    earlier = {e.coin for e in events if since <= e.day < day}
    out, seen = [], set()
    for e in sorted(events, key=lambda x: (x.day, x.exchange)):
        if e.day != day or e.coin in earlier or e.coin in seen:
            continue
        seen.add(e.coin)
        out.append(e)
    return out
