"""
Вселенная «топ-100 по капитализации» для модулей на альтах (шорт слома отскока, бот усреднения, сетка) — как в
исследованиях раундов 32–40 (scripts/cmc_universe.py, regime_study.build_universe / rank_by_day):
  снимок CoinMarketCap на 1-е число месяца, без стейблкоинов и обёрток; место — номер в этом списке;
  снимок действует со следующего дня (для дня D — последний снимок с датой < D);
  символ CMC → перп Bybit (как есть или с множителем 1000/10000/1000000); без перпа — место занято, торговли нет.
Снимки кешируются в CAP_CACHE_FILE (повторный запуск бота не ходит в CMC). Свечи Bybit с оборотом — для фильтра
ликвидности панели раунда 36 (медиана оборота за 30 дней ≥ $1 млн).
"""
from __future__ import annotations

import json
import statistics as st
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path

from breakout.config import state_path
from breakout.data import bybit_public
from breakout.indicators import Bar

CAP_CACHE_FILE = "breakout_cap_snapshots.json"
CMC_URL = "https://api.coinmarketcap.com/data-api/v3/cryptocurrency/listings/historical"
CMC_KEEP = 130                     # строк снимка до исключений — с запасом для топ-100
INSTRUMENTS_PATH = "/v5/market/instruments-info"
TICKERS_PATH = "/v5/market/tickers"
KLINE_PATH = "/v5/market/kline"
KLINE_LIMIT = 1000
MULTIPLIERS = ("1000", "10000", "1000000")
REUSED_SYMBOLS = frozenset({"LUNA"})
# та же таблица, что scripts/cmc_universe.STABLE_OR_WRAPPED (менять вместе)
STABLE_OR_WRAPPED = frozenset({
    "USDT", "USDC", "DAI", "FDUSD", "TUSD", "USDE", "USDS", "PYUSD", "USDD", "BUSD", "USD0", "RLUSD", "USDP", "FRAX",
    "WBTC", "WETH", "STETH", "WSTETH", "WEETH", "RETH", "CBBTC", "CBETH", "METH", "EZETH", "RSETH", "BTCB", "SOLVBTC",
    "LBTC", "JITOSOL", "MSOL", "BNSOL", "WBETH", "SUSDE", "SUSDS", "XAUT", "PAXG", "UST", "USTC",
    "USD1", "USDG", "USDTB", "BFUSD", "USDF", "GHO", "CRVUSD", "FRXUSD", "LUSD", "EURC", "USDB",
})
MIN_TURNOVER_USD, TURNOVER_DAYS, MIN_HISTORY_DAYS = 1e6, 30, 90
COIN_TYPES = frozenset({"", "innovation", "adventure"})                      # symbolType монеты у Bybit
PAPER_TYPES = frozenset({"stock", "xstocks", "etf", "commodity", "forex"})   # и бумаги; незнакомый вид — не монета, но виден в /breakout real
NOT_COINS_FILE = "not_coins.json"                                            # {"day", "names": не монеты по словам биржи, "odd": незнакомые виды}


@dataclass(frozen=True)
class CapSnapshot:
    day: str                        # дата снимка (1-е число)
    ranks: dict[str, int]           # тикер перпа Bybit (без USDT) → место


@dataclass
class Klines:
    closed: list[Bar]
    turnover: list[float]           # оборот в USDT по закрытым барам
    forming: Bar | None


# ───────────────────────── снимки капитализации ─────────────────────────

def snapshot_day_for(day: str) -> str:
    """Дата снимка, действующего в день day: 1-е число того же месяца, а в сам день 1-го — прошлого месяца."""
    d = date.fromisoformat(day)
    if d.day > 1:
        return d.replace(day=1).isoformat()
    prev = date(d.year - 1, 12, 1) if d.month == 1 else date(d.year, d.month - 1, 1)
    return prev.isoformat()


def map_symbol(sym: str, bases: set[str]) -> str | None:
    """Символ CMC → тикер перпа Bybit: как есть или с множителем спереди (1000PEPE) или сзади (SHIB1000)."""
    if sym in REUSED_SYMBOLS:
        return None
    if sym in bases:
        return sym
    for m in MULTIPLIERS:
        if m + sym in bases:
            return m + sym
        if sym + m in bases:
            return sym + m
    return None


def ranked_cmc_symbols(rows: list[dict]) -> list[str]:
    """Строки снимка CMC → символы по месту без стейблкоинов и обёрток (scripts/cmc_universe.ranked_symbols)."""
    def rank_of(r: dict) -> int:
        return int(r.get("cmcRank") or r.get("rank") or 0) or 10**9
    return [str(r["symbol"]).upper() for r in sorted(rows, key=rank_of)
            if str(r["symbol"]).upper() not in STABLE_OR_WRAPPED]


def build_snapshot(day: str, cmc_symbols: list[str], bases: set[str]) -> CapSnapshot:
    ranks: dict[str, int] = {}
    for place, sym in enumerate(cmc_symbols, start=1):
        ticker = map_symbol(sym, bases)
        if ticker is not None and ticker not in ranks:
            ranks[ticker] = place
    return CapSnapshot(day, ranks)


def _find_rows(x) -> list[dict] | None:
    if isinstance(x, list) and x and isinstance(x[0], dict) and "symbol" in x[0]:
        return x
    items = x.values() if isinstance(x, dict) else x if isinstance(x, list) else []
    for v in items:
        if (r := _find_rows(v)) is not None:
            return r
    return None


def fetch_cmc_rows(day: str, limit: int = CMC_KEEP) -> list[dict]:
    import requests
    data = requests.get(CMC_URL, params={"date": day, "limit": limit, "start": 1, "convertId": 2781}, timeout=30).json()
    rows = _find_rows(data)
    if not rows:
        raise RuntimeError(f"CoinMarketCap {day}: в ответе нет списка монет")
    return rows


def perp_type(perp: dict) -> str:
    return (perp.get("symbolType") or "").lower()


def is_coin(perp: dict) -> bool:
    """Перп на монету: биржа не пометила его акцией, фондом, сырьём или валютой и не назвала рынок базовой бумаги."""
    return perp_type(perp) in COIN_TYPES and not perp.get("marketRegion")


def usdt_perps() -> list[dict]:
    """Все USDT-перпы Bybit: символ, вид, рынок базовой бумаги."""
    perps: list[dict] = []
    cursor = ""
    while True:
        params = {"category": "linear", "limit": 1000} | ({"cursor": cursor} if cursor else {})
        page = bybit_public(INSTRUMENTS_PATH, params, "список перпов Bybit")["result"]
        perps += [i for i in page["list"] if i["symbol"].endswith("USDT")]
        cursor = page.get("nextPageCursor") or ""
        if not cursor:
            return perps


def not_coins(today: str | None = None) -> set[str]:
    """Перпы, которые Bybit сам называет акциями, фондами, сырьём и валютой: новые появляются каждую неделю, ручной список за ними не
    успевает (27.12: UNITREE, QNTX, ZHONGJI, ADI … бот считал монетами). Спрашиваем раз в день; биржа не ответила — прошлый список."""
    path = Path(state_path(NOT_COINS_FILE))
    kept, today = _read_cache(path), today or _day(int(time.time() * 1000))
    if kept.get("day") == today:
        return set(kept["names"])
    try:
        perps = usdt_perps()
    except (RuntimeError, KeyError, ImportError):
        perps = []
    names = sorted(i["symbol"][:-4] for i in perps if not is_coin(i))
    if not names or "BTC" in names:               # акции среди перпов есть всегда, а BTC — монета: иначе биржа ответила не то
        return set(kept.get("names", ()))
    _write_cache(path, {"day": today, "names": names, "odd": sorted({perp_type(i) for i in perps} - COIN_TYPES - PAPER_TYPES)})
    return set(names)


def not_coins_line(today: str | None = None) -> str:
    """Строка для /breakout real, если список биржи старше трёх дней, его нет или в нём незнакомый вид перпов; иначе пусто."""
    kept, today = _read_cache(Path(state_path(NOT_COINS_FILE))), today or _day(int(time.time() * 1000))
    day, odd = kept.get("day"), kept.get("odd")
    if not day or (date.fromisoformat(today) - date.fromisoformat(day)).days > 3:
        return f"  ⚠️ биржа не отдаёт список акций среди перпов ({'последний — ' + day if day else 'ни разу'}): новую акцию бот может принять за монету"
    return f"  ⚠️ у биржи незнакомый вид перпов: {', '.join(odd)} — монетами их не считаю" if odd else ""


def bybit_perp_bases() -> set[str]:
    """Базовые тикеры USDT-перпов Bybit на монеты, торгующихся сейчас."""
    import requests
    from market.market import BYBIT_PUBLIC, _throttle
    out: set[str] = set()
    cursor = ""
    while True:
        _throttle()
        params = {"category": "linear", "limit": 1000} | ({"cursor": cursor} if cursor else {})
        res = requests.get(f"{BYBIT_PUBLIC}{INSTRUMENTS_PATH}", params=params, timeout=20).json()["result"]
        out |= {i["symbol"][:-4] for i in res["list"]
                if i["symbol"].endswith("USDT") and i.get("contractType") == "LinearPerpetual"
                and i.get("status", "Trading") == "Trading"}           # приостановленные — мимо (аудит Qwen 25.11)
        cursor = res.get("nextPageCursor") or ""
        if not cursor:
            return out - not_coins()


def _read_cache(path: Path) -> dict[str, dict[str, int]]:
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _write_cache(path: Path, cache: dict) -> None:
    """Атомарная запись: сбой посередине не портит кеш."""
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(cache, ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)


def load_snapshot(snap_day: str, cache_file: str = CAP_CACHE_FILE, limit: int = CMC_KEEP) -> CapSnapshot:
    """Снимок на snap_day из кеша; нет — CoinMarketCap (limit строк) + перпы Bybit, запись в кеш."""
    path = Path(cache_file)
    cache = _read_cache(path)
    if snap_day in cache:
        return CapSnapshot(snap_day, cache[snap_day])
    snap = build_snapshot(snap_day, ranked_cmc_symbols(fetch_cmc_rows(snap_day, limit)), bybit_perp_bases())
    if len(snap.ranks) < 50:
        raise RuntimeError(f"снимок CMC {snap_day}: сопоставлено с перпами Bybit только {len(snap.ranks)} монет")
    cache[snap_day] = snap.ranks
    _write_cache(path, cache)
    return snap


def latest_cached(cache_file: str, before: str) -> CapSnapshot | None:
    """Последний снимок из кеша с датой раньше before (запасной вариант, если CoinMarketCap недоступен)."""
    cache = _read_cache(Path(cache_file))
    days = sorted(d for d in cache if d < before)
    return CapSnapshot(days[-1], cache[days[-1]]) if days else None


class CapUniverse:
    """Места по капитализации по дням; снимки подгружаются по требованию и живут в объекте (без глобального состояния).
    CoinMarketCap недоступен — берётся последний снимок из кеша (в warnings), новая попытка через RETRY_S."""

    RETRY_S = 6 * 3600
    MAX_FALLBACK_DAYS = 45            # запасной снимок старше — входы cap100 останавливаются (аудит Qwen 25.11)

    def __init__(self, cache_file: str = CAP_CACHE_FILE, loader=load_snapshot) -> None:
        self._cache_file = cache_file
        self._loader = loader
        self._snaps: dict[str, tuple[CapSnapshot, float | None]] = {}   # дата → (снимок, срок запасного или None)
        self.warnings: list[str] = []

    def snapshot(self, day: str) -> CapSnapshot:
        snap_day = snapshot_day_for(day)
        hit = self._snaps.get(snap_day)
        if hit is not None and (hit[1] is None or time.time() < hit[1]):
            return hit[0]
        try:
            snap, expiry = self._loader(snap_day, self._cache_file), None
        except Exception as e:
            snap, expiry = latest_cached(self._cache_file, snap_day), time.time() + self.RETRY_S
            if snap is None:
                raise RuntimeError(f"снимок CoinMarketCap {snap_day} не загружен и в кеше нет более раннего: {e}") from e
            age = (date.fromisoformat(snap_day) - date.fromisoformat(snap.day)).days
            if age > self.MAX_FALLBACK_DAYS:
                raise RuntimeError(f"снимок CoinMarketCap {snap_day} не загружен, последний в кеше {snap.day} старше "
                                   f"{self.MAX_FALLBACK_DAYS} дней — вселенная cap100 не обновлена, входов нет: {e}") from e
            self.warnings.append(f"снимок CoinMarketCap {snap_day} не загружен ({str(e)[:80]}) — взят {snap.day}")
        self._snaps[snap_day] = (snap, expiry)
        return snap

    def rank(self, symbol: str, day: str) -> int | None:
        return self.snapshot(day).ranks.get(symbol)

    def top(self, day: str, n: int) -> dict[str, int]:
        """Тикеры Bybit с местом ≤ n в снимке, действующем в день day."""
        return {s: r for s, r in self.snapshot(day).ranks.items() if r <= n}


# ───────────────────────── свечи с оборотом ─────────────────────────

def _day(ts_ms: int) -> str:
    return datetime.fromtimestamp(ts_ms / 1000, tz=timezone.utc).date().isoformat()


def parse_klines(rows: list[list[str]], bar_ms: int, now_ms: int) -> Klines:
    """Ответ Bybit /v5/market/kline (новые сверху) → закрытые бары по возрастанию + формирующийся отдельно."""
    ordered = sorted(rows, key=lambda r: int(r[0]))
    bars = [Bar(int(r[0]), _day(int(r[0])), float(r[1]), float(r[2]), float(r[3]), float(r[4])) for r in ordered]
    turnover = [float(r[6]) for r in ordered]
    if bars and bars[-1].t + bar_ms > now_ms:
        return Klines(bars[:-1], turnover[:-1], bars[-1])
    return Klines(bars, turnover, None)


def bybit_klines(symbol: str, interval: str, bar_ms: int, limit: int = KLINE_LIMIT) -> Klines:
    """Последние limit свечей перпа {symbol}USDT (interval: "60", "D") с оборотом; лимит частоты — повтор с паузой
    (data.bybit_public); ошибка Bybit — RuntimeError."""
    data = bybit_public(KLINE_PATH, {"category": "linear", "symbol": f"{symbol}USDT", "interval": interval,
                                     "limit": limit}, f"свечи {symbol}")
    return parse_klines(data["result"]["list"], bar_ms, int(time.time() * 1000))


def bybit_turnover24h() -> dict[str, float]:
    """Оборот за 24 ч ($) всех USDT-перпов Bybit одним запросом — кандидаты вселенной turn20 (шорт отскока, 320)."""
    rows = bybit_public(TICKERS_PATH, {"category": "linear"}, "тикеры Bybit")["result"]["list"]
    return {r["symbol"][:-4]: float(r.get("turnover24h") or 0.0) for r in rows if r["symbol"].endswith("USDT")}


def turnover_ranks(turnovers: dict[str, list[float]], min_bars: int) -> dict[str, int]:
    """Место по медиане оборота 30 дней ДО последнего закрытого дня (как r320.turnover_ranks; 1 — крупнейший); монеты
    с историей не длиннее min_bars дневок — без места."""
    med = {s: st.median(t[-TURNOVER_DAYS - 1:-1]) for s, t in turnovers.items() if len(t) > min_bars}
    return {s: n + 1 for n, s in enumerate(sorted(med, key=lambda s: (-med[s], s)))}


class TurnUniverse:
    """Места по обороту: медиана 30 закрытых дней среди перпов Bybit без BTC, акций и стейблов (K+, раунд 454: на таком
    списке считались все раунды сетки). Список дня собирается один раз: дневки CANDIDATES крупнейших по обороту за
    24 часа; не собрался — RuntimeError, стартов в этот час нет. Списки последних KEEP_DAYS дней лежат в файле: по ним
    сверка видит, из чего выбирал бот."""

    CANDIDATES, KNOWN_MIN = 250, 100
    KEEP_PLACES, KEEP_DAYS = 150, 45

    def __init__(self, file: str, skip: Callable[[], set[str]], turnover24h: Callable[[], dict[str, float]] = bybit_turnover24h,
                 daily: Callable[[str], Klines] | None = None) -> None:
        self._file, self._skip, self._turnover24h = Path(file), skip, turnover24h
        self._daily = daily or (lambda s: bybit_klines(s, "D", 86_400_000, TURNOVER_DAYS + 5))
        self._days: dict[str, list[str]] = _read_cache(self._file)
        self.warnings: list[str] = []

    def days(self) -> list[str]:
        """За какие дни списки сохранены."""
        return sorted(self._days)

    def top(self, day: str, n: int) -> dict[str, int]:
        """Тикеры Bybit с местом ≤ n по обороту на закрытие дня day."""
        if day not in self._days:
            self._days[day] = self._build(day)
            self._days = {d: self._days[d] for d in sorted(self._days)[-self.KEEP_DAYS:]}
            _write_cache(self._file, self._days)
        return {s: k for k, s in enumerate(self._days[day][:n], start=1)}

    def _build(self, day: str) -> list[str]:
        day24, skip = self._turnover24h(), self._skip()
        pool = sorted((s for s in day24 if s not in skip), key=lambda s: -day24[s])[:self.CANDIDATES]
        turn: dict[str, float] = {}
        lost: list[str] = []
        for sym in pool:
            try:
                k = self._daily(sym)
            except Exception as e:
                lost.append(f"{sym}: {str(e)[:60]}")
                continue
            known = [x for b, x in zip(k.closed, k.turnover) if b.day <= day][-TURNOVER_DAYS:]
            if len(known) == TURNOVER_DAYS:
                turn[sym] = st.median(known)
        if len(turn) < min(self.KNOWN_MIN, len(pool) // 2 + 1):
            raise RuntimeError(f"места по обороту на {day}: дневки есть только у {len(turn)} монет из {len(pool)} — {'; '.join(lost[:3])}")
        if lost:
            self.warnings.append(f"места по обороту на {day}: без дневок {len(lost)} монет — {'; '.join(lost[:3])}")
        return sorted(turn, key=lambda s: (-turn[s], s))[:self.KEEP_PLACES]


def liquid_enough(turnover: list[float], i: int) -> bool:
    """Фильтр панели раунда 36: ≥ 90 дней истории до дня i и медиана оборота за 30 дней ≥ $1 млн."""
    if i < MIN_HISTORY_DAYS or i + 1 < TURNOVER_DAYS:
        return False
    return st.median(turnover[i - TURNOVER_DAYS + 1:i + 1]) >= MIN_TURNOVER_USD
