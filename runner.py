"""
Цикл модулей BREAKOUT: отдельный daemon-поток, расписание по модулю. Модель — DRY; REAL-ноги — breakout/real.py
(после цикла модели и сверка каждые REAL_SYNC_MINUTES, если у модуля включён REAL или есть открытые ноги).

Один цикл модуля:
  1) отложенные сигналы → вход по open следующего бара (если он уже есть);
     акции входят сразу по цене Bybit в момент сигнала (раунд 12D), отложенными остаются только без цены;
  2) открытые позиции → применить все новые закрытые бары (выход/трейлинг/BE);
  3) последний закрытый бар → новые сигналы, слоты по приоритету (пробой — моментум, провал — глубина),
     не больше daily_cap новых за цикл, если он задан.
Обработка привязана к барам и идемпотентна: повторный запуск не дублирует сделки.
При первом запуске модуля сигналы на уже закрытом баре не берутся (только курсор).
Вселенная cap100 (шорт слома отскока): альты топ-100 по капитализации (breakout/universe.py), раз в сутки после 00:15 UTC;
дневки берутся один раз на проход расписания (KlineCache) — модули cap100 видят одни и те же свечи. Модуль cap100 на 4H
(YOUNG_SHORT_4H) — раз за свечу 4H через 15 минут после её закрытия; место и оборот — по дневкам на день режима свечи.
Сделкам крипты при входе пишутся метки DRY-пакета 3.11 (состояние монеты и BTC накануне, сжатие) — на модель не влияют.
Модули с докупками (LADDERS: бот усреднения, сетка) ведёт breakout/ladder_runner.py в том же потоке.
Недельные корзины (BASKETS: M28BULL) — breakout/basket.py, раз в сутки после BASKET run_utc, в том же потоке.
Наблюдение «лонг после выхода сетки вниз» (REBOUNDS) — breakout/rebound.py, раз в час, в том же потоке.
Наблюдение «прострел при отрицательном фандинге → DCA-бот» (PUMPS) — breakout/pump.py, раз в час.
Шорт-сетка K (SHORT_GRIDS) — breakout/short_grid.py, раз в час, в том же потоке. Лонг-сетка K+ R1 (LONG_GRIDS) —
breakout/long_grid.py, так же. Лонг «провал» (PROVALS) — breakout/proval.py, так же. Растущая сетка 285 без сигнала
(TREND_GRIDS) — breakout/trend_grid.py, так же (снимки CMC — отдельный кеш на 360 строк).
Месячная корзина акций (STOCK_XSECS, раунд 173) — breakout/stock_xsec.py, раз в сутки после run_utc, в том же потоке.
Сетка от уровня на акциях (STOCK_GRIDS, 304) — breakout/stock_grid.py, так же (дневки Yahoo — общий кеш прохода).
Вселенная listings (шорт после листинга, 150e): раз в сутки обновляются списки рынков Binance / OKX / Upbit
(breakout/listings.py); монеты, вчера залистованные там и торгующиеся на Bybit, + монеты открытых позиций. Курсор
таких монет появляется в день события — сигнал берётся и без прошлого курсора (повтор того же бара курсор не пропустит).
Вселенная unlocks (шорт перед разлоком, 151d): календарь разлоков (breakout/unlocks.py, файл от scripts/unlock_calendar.py);
монеты с разлоком ≥ 3% через 8 дней после вчера, торгующиеся на Bybit, + монеты открытых позиций; курсор — как у listings.
"""
from __future__ import annotations

import json
import statistics
import threading
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

from breakout import (basket, grid_real, journal, ladder_runner, listings, live_grid, long_grid, proval, pump, real, rebound,
                      short_grid, sides, stock_grid, stock_xsec, trend_grid, unlocks)
from breakout.config import (
    ASIA_STOCKS, ASIA_UNITS_PER_USD, CRYPTO_MAJORS, EMA_FAST, EMA_SLOW, FUNDING_LOOKBACK_MS, LADDERS, LISTINGS_STATE_FILE,
    MODULES, UNLOCKS_CALENDAR_FILE, BASKETS, LONG_GRIDS, PROVALS, PUMPS, REBOUNDS, SHORT_GRIDS, STOCK_XSECS, BasketConfig,
    AVG_GRIDS, NONSTOPS, TREND_GRID_CAP_FILE, TREND_GRID_CAP_KEEP, TREND_GRIDS, STOCK_GRIDS,
    PRICE_MATCH_TOLERANCE, REAL_SYNC_MINUTES, SIDE_MARK, SQUEEZE_ATR_PCT, SQUEEZE_ATR_RANK, SQUEEZE_LOOKBACK_DAYS,
    STOCK_FUNDS, STOCK_TICKER_MAP_FILE, ModuleConfig, state_path,
)
from breakout.data import (
    ASIA_CLOSE_UTC_HOUR, NYSE_CLOSE_UTC_HOUR, Candles, bybit_candles, bybit_public, crowd_positioning, exchange_price,
    funding_history,
    market_quote, prices_match, scale_bars, stock_candles, stock_tokens_all, stock_universe,
)
from breakout.engine import (
    FIXED_EXIT_STRATEGIES, Position, SignalContext, SymbolView, allowed_direction, apply_bar, detect_signal,
    exposure_of, fill_entry, fill_entry_at, funding_blocks, momentum, regime_day, settle_funding, signal_atr,
    signal_context, signal_priority, signal_stop, take_slots, apply_split, split_factor, StopHit, close_at,
    minute_stop_hit, r_at_price, crossed_down,
)
from breakout.exchange import BybitClient
from breakout.indicators import (
    Bar, atr_sma, breadth_above, btc_labels, coin_labels, days_after_bull, from_ema200_atr, from_max_close, market_btc_states, market_deep,
    market_month, market_regimes, market_states4, market_tide,
    rise_from_low, turnover_ratio,
)
from breakout.universe import (
    STABLE_OR_WRAPPED, CapUniverse, Klines, TurnUniverse, bybit_klines, bybit_perp_bases, bybit_turnover24h, liquid_enough, map_symbol,
    turnover_ranks,
)

SendFn = Callable[[int, str], None]
LOOP_SECONDS = 60
BAR_RUN_AFTER_MIN = 2                # крипта: через 2 минуты после закрытия бара (аудит v9: раньше — раз в 15 / 30 минут,
                                     # REAL входил до 15–30 минут позже open бара модели)
STOP_WATCH_MINUTES = 5               # минутная проверка стопов DRY (10.12): раз в 5 минут, по закрытым минутам Bybit
MINUTE_MS = 60_000
CYCLE_RETRY_MIN = 5                  # упавший цикл модуля повторяется через 5 минут, а не на следующем баре
STOCK_RUN_AFTER_UTC = (21, 40)
ASIA_RUN_AFTER_UTC = (8, 45)         # после закрытия Гонконга (08:00 UTC) и обновления Yahoo
BYBIT_DAILY_RUN_UTC = (0, 2)         # модули на дневках Bybit: после закрытия UTC-дня (аудит v9: было 00:15)
DAY_MS = 86_400_000
CAP_TOP_N = 100
TURN_TOP_N, TURN_CANDIDATES, TURN_MIN_BARS = 20, 80, 260   # turn20 (320): топ-20 по обороту среди 80 крупнейших за 24 ч,
                                                           # место — у монет с историей > 260 дневок (как r320)
TURN100_CANDIDATES, TURN100_MIN_DAYS, TURN100_MIN_TURN, TURN100_MIN_ATR = 160, 90, 1e6, 0.02   # turn100 (423)
TURN1M_CANDIDATES, TURN1M_DAYS, TURN1M_MIN_DAYS, TURN1M_MIN_DAY24, TURN1M_MIN_TURN, TURN1M_KNOWN = 350, 260, 60, 3e5, 1e6, 60   # turn1m (433)
CROSS4H_BARS, CROSS4H_WAIT = 1000, 10          # свечей 4 ч на монету: хватает и на дневные средние; дней после дневного креста (434)
STRONG_TOP, STRONG_DAYS = 20, 90       # strong20 (453): место по медиане оборота 30 дней среди перпов с историей от 90 дней
STOCK10_TOP, STOCK10_DAYS, STOCK10_MIN_TURN = 10, 60, 5e7   # stock10 (452): место по медиане оборота за 60 дней, не меньше $50 млн в день
EVENT_UNIVERSES = ("listings", "unlocks")   # курсор монеты появляется в день события


class StockCandleCache:
    """Дневки Yahoo на один проход расписания: модули акций запускаются друг за другом в 21:40 UTC — без кеша каждый
    скачивает те же ~230 тикеров заново (риск ограничений Yahoo). Живёт в цикле _loop, не глобально."""

    def __init__(self, ttl_s: float = 1800.0) -> None:
        self._ttl = ttl_s
        self._items: dict[tuple[str, int], tuple[float, Candles]] = {}

    def get(self, yf_ticker: str, close_utc_hour: int = NYSE_CLOSE_UTC_HOUR) -> Candles:
        now = time.time()
        key = (yf_ticker, close_utc_hour)
        hit = self._items.get(key)
        if hit is not None and now - hit[0] < self._ttl:
            return hit[1]
        candles = stock_candles(yf_ticker, close_utc_hour)
        self._items[key] = (now, candles)
        return candles


class KlineCache:
    """Свечи Bybit с оборотом на один проход расписания: модули cap100 запускаются друг за другом после 00:15 UTC и берут
    одни и те же ~100 монет — без кеша запросов в разы больше (лимит частоты Bybit, 4.11). Запись живёт до конца
    текущего бара (новый закрытый бар — новая загрузка) и не дольше ttl_s. Живёт в цикле _loop, не глобально."""

    def __init__(self, ttl_s: float = 1800.0) -> None:
        self._ttl = ttl_s
        self._items: dict[tuple[str, str, int], tuple[float, Klines]] = {}

    def get(self, symbol: str, interval: str, bar_ms: int) -> Klines:
        now = time.time()
        key = (symbol, interval, int(now * 1000) // bar_ms)
        hit = self._items.get(key)
        if hit is not None and now - hit[0] < self._ttl:
            return hit[1]
        k = bybit_klines(symbol, interval, bar_ms)
        self._items = {x: v for x, v in self._items.items() if x[1] != interval or x[2] == key[2]}   # прошлые бары
        self._items[key] = (now, k)
        return k


@dataclass
class CycleReport:
    signals: list[Position] = field(default_factory=list)
    opened: list[Position] = field(default_factory=list)
    closed: list[Position] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    blocked: set[str] = field(default_factory=set)   # без новых входов (цена не сверилась)
    regime: str | None = None
    ranks: dict[str, int] = field(default_factory=dict)   # вселенная cap100: место монеты в день последнего бара
    ranks_prev: dict[str, int] = field(default_factory=dict)   # ... и накануне (первый день сочетания у laggard_long)
    liquid: dict[str, bool] = field(default_factory=dict)      # cap100 на 4H: оборот по дневкам в день режима свечи
    listings: dict[str, listings.ListingEvent] = field(default_factory=dict)   # listings: перп Bybit → событие вчера
    unlocks: dict[str, unlocks.UnlockEvent] = field(default_factory=dict)      # unlocks: перп Bybit → разлок через 8 дней
    notes: list[str] = field(default_factory=list)       # события модели для отчёта (сплит акции)
    cursors: list[tuple[str, int]] = field(default_factory=list)   # просмотренные бары — в журнал после записи сделок
    reasons: Counter = field(default_factory=Counter)  # причины отсева монет в find_signals (аудит 14.12, п. 7.1)


# ───────────────────────── данные цикла ─────────────────────────

def load_index(symbol: str, crypto: bool, close_utc_hour: int = NYSE_CLOSE_UTC_HOUR,
               kind: str = "e50_200") -> dict[str, str]:
    """Режим рынка по дням по дневкам индекса: e50_200 — BULL/NEUTRAL/BEAR; state4 — BULL/ОТКАТ/ОТСКОК/BEAR (39б)."""
    bars = (bybit_candles(symbol, "D", DAY_MS).closed if crypto
            else stock_candles(symbol, close_utc_hour).closed)
    if len(bars) < EMA_SLOW + 50:
        raise RuntimeError(f"мало истории {symbol} для режима ({len(bars)} баров)")
    if kind == "state4":
        return market_states4(bars, EMA_FAST, EMA_SLOW)
    if kind == "btc_state":
        return market_btc_states(bars, EMA_FAST, EMA_SLOW)
    if kind == "deep":
        return market_deep(bars, EMA_SLOW)
    if kind != "e50_200":
        raise ValueError(f"неизвестный regime_kind {kind}")
    return market_regimes(bars, EMA_FAST, EMA_SLOW)


def load_markets(cfg: ModuleConfig) -> dict[str, dict[str, str]]:
    """Индекс → режим по дням: у азиатского модуля — индексы рынков его бумаг, у остальных — один."""
    if cfg.region == "asia":
        return {m: load_index(m, False, ASIA_CLOSE_UTC_HOUR) for m in sorted({m for _, m in ASIA_STOCKS.values()})}
    return {cfg.market_symbol: load_index(cfg.market_symbol, cfg.asset == "crypto", kind=cfg.regime_kind)}


def market_of(cfg: ModuleConfig, sym: str) -> str:
    return ASIA_STOCKS[sym][1] if cfg.region == "asia" else cfg.market_symbol


def regime_label(markets: dict[str, dict[str, str]]) -> str:
    last = {m: book[max(book)] for m, book in markets.items()}
    if len(last) == 1:
        return next(iter(last.values()))
    return " / ".join(f"{m.lstrip('^')} {r}" for m, r in last.items())


def asia_in_usd(sym: str, closed: list[Bar]) -> list[Bar]:
    """Дневки биржи (местная валюта) → цена токена Bybit: множитель = цена Bybit / последний close ≈ 1 / курс."""
    price = exchange_price(sym)
    if price is None or price <= 0:
        raise RuntimeError("нет цены Bybit для пересчёта")
    k = price / closed[-1].c
    units = ASIA_UNITS_PER_USD[ASIA_STOCKS[sym][0].rpartition(".")[2]]
    if abs(k * units - 1) > PRICE_MATCH_TOLERANCE:
        raise RuntimeError(f"множитель {k:.6g} не похож на 1/{units:g} — цена не пересчитана")
    return scale_bars(closed, k)


def young_symbols(cache: StockCandleCache | None) -> list[str]:
    """Токены акций без пригодной истории на бирже: нет тикера Yahoo (pre-IPO, не США), истории меньше, чем нужно модулю
    акций, или цена Yahoo не сверилась с Bybit (под тикером другой инструмент). Их ведёт модуль на свечах Bybit."""
    need = MODULES["BREAKOUT_STOCK"].entry_n + EMA_FAST
    load = cache.get if cache is not None else stock_candles
    out = []
    for sym, yf_sym in stock_tokens_all(STOCK_TICKER_MAP_FILE).items():
        if sym in ASIA_STOCKS:                    # их ведёт BREAKOUT_STOCK_ASIA
            continue
        if yf_sym is None:
            out.append(sym)
            continue
        try:
            closed = load(yf_sym).closed
        except Exception:
            out.append(sym)
            continue
        if len(closed) <= need or not prices_match(closed[-1].c, exchange_price(sym), PRICE_MATCH_TOLERANCE):
            out.append(sym)
    return out


def yesterday_utc() -> str:
    return (datetime.now(timezone.utc) - timedelta(days=1)).date().isoformat()


def universe_day(cfg: ModuleConfig, now: datetime) -> str:
    """День снимка вселенной для последнего закрытого бара: D1 — вчера; 4H — день режима последней закрытой свечи 4H
    (накануне её дня, как engine.regime_day)."""
    if cfg.interval == "D":
        return (now - timedelta(days=1)).date().isoformat()
    last = int(now.timestamp() * 1000) // cfg.bar_ms * cfg.bar_ms - cfg.bar_ms
    return (datetime.fromtimestamp(last / 1000, tz=timezone.utc).date() - timedelta(days=1)).isoformat()


def day_liquid(sym: str, day: str, load: Callable[[str, str, int], Klines]) -> bool:
    """Фильтр ликвидности панели раунда 36 (universe.liquid_enough) на день day по дневкам Bybit — для модулей 4H."""
    k = load(sym, "D", DAY_MS)
    idx = next((n for n in range(len(k.closed) - 1, -1, -1) if k.closed[n].day == day), None)
    return idx is not None and liquid_enough(k.turnover, idx)


def load_cap_views(cfg: ModuleConfig, report: CycleReport, cap: CapUniverse,
                   klines: KlineCache | None = None) -> dict[str, SymbolView]:
    """Альты топ-100 по капитализации (без BTC) на последний закрытый день + монеты открытых позиций; свечи Bybit с
    оборотом. Молодые монеты без EMA200 сигналов дать не могут — пропускаются молча. Место — на день режима последнего
    бара (D1 — его день; 4H — накануне); у 4H ликвидность — по дневкам на тот же день."""
    held = {p.symbol for p in journal.load_positions(cfg.name, ("open", "pending"))}
    now = datetime.now(timezone.utc)
    symbols = sorted((set(cap.top(universe_day(cfg, now), CAP_TOP_N)) - {cfg.market_symbol}) | held)
    load = klines.get if klines is not None else bybit_klines
    views: dict[str, SymbolView] = {}
    for sym in symbols:
        try:
            k = load(sym, cfg.interval, cfg.bar_ms)
        except Exception as e:
            report.errors.append(f"{sym}: {e}")
            continue
        if len(k.closed) <= EMA_SLOW and sym not in held:
            continue
        views[sym] = SymbolView.build(sym, k.closed, k.forming, k.turnover)
        if k.closed:
            record_rank(cfg, sym, k.closed, cap, report, load)
    report.errors.extend(cap.warnings)
    cap.warnings.clear()
    return views


def record_rank(cfg: ModuleConfig, sym: str, closed: list[Bar], cap: CapUniverse, report: CycleReport,
                load: Callable[[str, str, int], Klines]) -> None:
    """Место монеты на день режима последнего бара; D1 — и накануне; 4H — оборот по дневкам (сбой — без входа)."""
    day = regime_day(closed[-1], cfg.interval)
    rank = cap.rank(sym, day)
    if rank is not None:
        report.ranks[sym] = rank
    if cfg.interval == "D":
        prev = cap.rank(sym, closed[-2].day) if len(closed) >= 2 else None
        if prev is not None:
            report.ranks_prev[sym] = prev
        return
    if rank is None or rank > CAP_TOP_N:
        return
    try:
        report.liquid[sym] = day_liquid(sym, day, load)
    except Exception as e:
        report.errors.append(f"{sym}: оборот по дневкам не проверен ({e}) — без новых входов")


def listing_events(report: CycleReport, now: datetime) -> None:
    """Обновить списки рынков бирж и записать в report вчерашние листинги монет с перпом Bybit (первая биржа дня)."""
    report.errors.extend(listings.refresh(LISTINGS_STATE_FILE, int(now.timestamp() * 1000),
                                          excluded=STABLE_OR_WRAPPED))
    day = (now - timedelta(days=1)).date().isoformat()
    events = listings.first_events_on(listings.stored_events(LISTINGS_STATE_FILE), day)
    if not events:
        return
    bases = bybit_perp_bases()
    for ev in events:
        sym = map_symbol(ev.coin, bases)
        if sym is not None and sym not in report.listings:
            report.listings[sym] = ev


def unlock_events(report: CycleReport, now: datetime) -> None:
    """Записать в report разлоки ≥ 3% через 8 дней после вчера у монет с перпом Bybit; нет календаря — ошибка цикла."""
    try:
        events = unlocks.load_calendar(UNLOCKS_CALENDAR_FILE, int(now.timestamp() * 1000))
    except RuntimeError as e:
        report.errors.append(str(e))
        return
    found = unlocks.signals_on(events, (now - timedelta(days=1)).date().isoformat())
    if not found:
        return
    bases = bybit_perp_bases()
    for ev in found:
        sym = map_symbol(ev.coin, bases)
        if sym is not None and sym not in report.unlocks:
            report.unlocks[sym] = ev


def load_listing_views(cfg: ModuleConfig, report: CycleReport,
                       klines: KlineCache | None = None) -> dict[str, SymbolView]:
    """Вселенная listings: вчерашние листинги на Binance / OKX / Upbit с перпом Bybit + монеты открытых позиций."""
    listing_events(report, datetime.now(timezone.utc))
    return event_views(cfg, report, set(report.listings), klines)


def load_unlock_views(cfg: ModuleConfig, report: CycleReport,
                      klines: KlineCache | None = None) -> dict[str, SymbolView]:
    """Вселенная unlocks: монеты с разлоком через 8 дней после вчера с перпом Bybit + монеты открытых позиций."""
    unlock_events(report, datetime.now(timezone.utc))
    return event_views(cfg, report, set(report.unlocks), klines)


def event_views(cfg: ModuleConfig, report: CycleReport, symbols: set[str],
                klines: KlineCache | None = None) -> dict[str, SymbolView]:
    """Дневки событийной вселенной: монеты событий + монеты открытых позиций модуля."""
    held = {p.symbol for p in journal.load_positions(cfg.name, ("open", "pending"))}
    load = klines.get if klines is not None else bybit_klines
    views: dict[str, SymbolView] = {}
    for sym in sorted(symbols | held):
        try:
            k = load(sym, cfg.interval, cfg.bar_ms)
        except Exception as e:
            report.errors.append(f"{sym}: {e}")
            continue
        views[sym] = SymbolView.build(sym, k.closed, k.forming, k.turnover)
    return views


def load_turn_views(cfg: ModuleConfig, report: CycleReport, klines: KlineCache | None = None) -> dict[str, SymbolView]:
    """Вселенная turn20 (шорт отскока, 320): USDT-перпы Bybit без стейблов и BTC; кандидаты — TURN_CANDIDATES
    крупнейших по обороту 24 ч (один запрос), место — по медиане оборота 30 дней до последнего закрытого дня среди
    кандидатов с историей > TURN_MIN_BARS дневок (universe.turnover_ranks); + монеты открытых позиций. Сбой тикеров —
    ведутся только открытые позиции."""
    held = {p.symbol for p in journal.load_positions(cfg.name, ("open", "pending"))}
    try:
        day24 = bybit_turnover24h()
    except Exception as e:
        report.errors.append(f"тикеры Bybit: {e} — без новых входов")
        day24 = {}
    pool = sorted((s for s in day24 if s not in STABLE_OR_WRAPPED and s != cfg.market_symbol),
                  key=lambda s: -day24[s])[:TURN_CANDIDATES]
    load = klines.get if klines is not None else bybit_klines
    views: dict[str, SymbolView] = {}
    turns: dict[str, list[float]] = {}
    for sym in sorted(set(pool) | held):
        try:
            k = load(sym, cfg.interval, cfg.bar_ms)
        except Exception as e:
            report.errors.append(f"{sym}: {e}")
            continue
        if len(k.closed) <= EMA_SLOW and sym not in held:
            continue
        views[sym] = SymbolView.build(sym, k.closed, k.forming, k.turnover)
        if sym in pool:
            turns[sym] = k.turnover
    report.ranks.update(turnover_ranks(turns, TURN_MIN_BARS))
    return views


def turn100_pool(cfg: ModuleConfig, report: CycleReport, load: Callable[[str, str, int], Klines]) -> list[str]:
    """Первая сотня перпов Bybit по медиане оборота 30 закрытых дней (423): без акций, стейблов и BTC; ≥ 90 дневок, оборот от
    $1 млн, ATR14 дня от 2% цены. Места и ликвидность — в report."""
    from breakout.grid_avg import not_crypto
    try:
        day24 = bybit_turnover24h()
    except Exception as e:
        report.errors.append(f"тикеры Bybit: {e} — без новых входов")
        return []
    skip = not_crypto() | {cfg.market_symbol, "ETHBTC"}
    turn: dict[str, float] = {}
    lively: set[str] = set()
    for sym in sorted((s for s in day24 if s not in skip), key=lambda s: -day24[s])[:TURN100_CANDIDATES]:
        try:
            k = load(sym, "D", DAY_MS)
        except Exception as e:
            report.errors.append(f"{sym}: {e}")
            continue
        if len(k.closed) <= TURN100_MIN_DAYS:
            continue
        turn[sym] = statistics.median(k.turnover[-30:])
        if atr_sma(k.closed, 14)[-1] >= TURN100_MIN_ATR * k.closed[-1].c:
            lively.add(sym)
    top = sorted(turn, key=lambda s: (-turn[s], s))[:CAP_TOP_N]
    report.ranks.update({s: n + 1 for n, s in enumerate(top)})
    report.liquid.update({s: s in lively and turn[s] >= TURN100_MIN_TURN for s in top})
    return [s for s in top if report.liquid[s]]


def load_turn100_views(cfg: ModuleConfig, report: CycleReport, klines: KlineCache | None = None) -> dict[str, SymbolView]:
    """Свечи 4 ч монет turn100 и открытых позиций. Рынок не тот — грузятся только монеты открытых позиций."""
    held = {p.symbol for p in journal.load_positions(cfg.name, ("open", "pending"))}
    load = klines.get if klines is not None else bybit_klines
    days = load_index(cfg.market_symbol, True, kind=cfg.regime_kind)
    pool = turn100_pool(cfg, report, load) if days[max(days)] in cfg.short_regimes else []
    views: dict[str, SymbolView] = {}
    for sym in sorted(set(pool) | held):
        try:
            k = load(sym, cfg.interval, cfg.bar_ms)
        except Exception as e:
            report.errors.append(f"{sym}: {e}")
            continue
        if len(k.closed) > cfg.entry_n or sym in held:
            views[sym] = SymbolView.build(sym, k.closed, k.forming, k.turnover)
    return views


def load_tide(cfg: ModuleConfig, report: CycleReport) -> tuple[dict[str, dict[str, str]], dict[str, SymbolView]]:
    """433: дневки перпов Bybit (без акций и стейблов) одним проходом → рынок ПРИЛИВ / ОТЛИВ по дням и монеты. Свечи не держим в
    памяти до завтра: 260 дней на ~300 монет. Места и порог оборота $1 млн — в report."""
    from breakout.grid_avg import not_crypto
    held = {p.symbol for p in journal.load_positions(cfg.name, ("open", "pending"))}
    skip, day24 = not_crypto() | {"ETHBTC"}, bybit_turnover24h()
    pool = sorted((s for s, v in day24.items() if s not in skip and v >= TURN1M_MIN_DAY24), key=lambda s: -day24[s])[:TURN1M_CANDIDATES]
    got: dict[str, Klines] = {}
    for sym in dict.fromkeys([*pool, *sorted(held)]):
        try:
            k = bybit_klines(sym, "D", DAY_MS, TURN1M_DAYS)
        except Exception as e:
            report.errors.append(f"{sym}: {e}")
            continue
        if len(k.closed) >= TURN1M_MIN_DAYS or sym in held:
            got[sym] = k
    days = market_tide([(k.closed, k.turnover) for k in got.values()])
    last = max((k.closed[-1].day for k in got.values()), default=None)
    if len(got) < TURN1M_KNOWN or last not in days:
        raise RuntimeError(f"рынок «прилив / отлив» не посчитан: монет со свечами {len(got)}")
    turn = {s: statistics.median(k.turnover[-30:]) for s, k in got.items()}
    report.ranks.update({s: n + 1 for n, s in enumerate(sorted(turn, key=lambda s: (-turn[s], s)))})
    report.liquid.update({s: v >= TURN1M_MIN_TURN for s, v in turn.items()})
    return {cfg.market_symbol: days}, {s: SymbolView.build(s, k.closed, k.forming, k.turnover) for s, k in got.items()}


def load_tide_4h(cfg: ModuleConfig, report: CycleReport) -> tuple[dict[str, dict[str, str]], dict[str, SymbolView]]:
    """434: рынок и список монет — по дневкам (load_tide); свечи 4 ч — только у монет, где дневная EMA9 ушла под EMA26 не раньше
    CROSS4H_WAIT дней назад, и у открытых позиций. Рынок не тот — только у открытых позиций."""
    markets, days = load_tide(cfg, report)
    if cfg.regime_kind == "btc_month":          # 446: рынок — рост BTC за 30 дней, а не доля монет выше EMA50
        if cfg.market_symbol not in days:
            raise RuntimeError(f"нет дневок {cfg.market_symbol} — рынок не посчитан")
        markets = {cfg.market_symbol: market_month(days[cfg.market_symbol].bars)}
    held = {p.symbol for p in journal.load_positions(cfg.name, ("open", "pending"))}
    known = markets[cfg.market_symbol]
    go = known[max(known)] in cfg.short_regimes
    fresh = {s for s, v in days.items() if go and report.liquid.get(s) and crossed_down([b.c for b in v.bars], CROSS4H_WAIT) is not None}
    views: dict[str, SymbolView] = {}
    for sym in sorted(fresh | held):
        try:
            k = bybit_klines(sym, cfg.interval, cfg.bar_ms, CROSS4H_BARS)
        except Exception as e:
            report.errors.append(f"{sym}: {e}")
            continue
        if k.closed:
            views[sym] = SymbolView.build(sym, k.closed, k.forming, k.turnover)
    return markets, views


def load_strong_views(cfg: ModuleConfig, report: CycleReport, klines: KlineCache | None = None) -> dict[str, SymbolView]:
    """453: дневки первых STRONG_TOP монет по обороту (список дня — общий с K+; история от STRONG_DAYS дней, оборот от $1 млн) и
    открытых позиций. Рынок не тот — только открытые."""
    held = {p.symbol for p in journal.load_positions(cfg.name, ("open", "pending"))}
    load = klines.get if klines is not None else bybit_klines
    days = load_index(cfg.market_symbol, True, kind=cfg.regime_kind)
    today = max(days)
    line: list[str] = []
    if days[today] in cfg.long_regimes:
        try:
            places = TurnUniverse(LONG_GRIDS["BREAKOUT_LONG_GRID_KPLUS"].places_file, places_skip)
            line = list(places.top(today, places.KEEP_PLACES))
        except RuntimeError as e:
            report.errors.append(f"{e} — без новых входов")
    views: dict[str, SymbolView] = {}
    for sym in [*line, *sorted(held - set(line))]:
        if len(report.ranks) >= STRONG_TOP and sym not in held:
            continue
        try:
            k = load(sym, "D", cfg.bar_ms)
        except Exception as e:
            report.errors.append(f"{sym}: {e}")
            continue
        if not k.closed:
            continue
        known = sym in line and len(k.closed) >= STRONG_DAYS and statistics.median(k.turnover[-30:]) >= TURN100_MIN_TURN
        if not known and sym not in held:
            continue
        views[sym] = SymbolView.build(sym, k.closed, k.forming, k.turnover)
        if known and len(report.ranks) < STRONG_TOP:
            report.ranks[sym] = len(report.ranks) + 1
    return views


def rank_stocks(views: dict[str, SymbolView], kinds: dict[str, str], report: CycleReport) -> None:
    """452: место акции по медиане оборота за 60 дней, без фондов. Оборота нет ни у кого — новых входов нет, открытые сделки ведутся."""
    turn = {s: statistics.median(v.turnover[-STOCK10_DAYS:]) for s, v in views.items()
            if len(v.turnover) >= STOCK10_DAYS and (kinds[s] == "EQUITY" if kinds[s] else s not in STOCK_FUNDS)}
    line = sorted((s for s, x in turn.items() if x >= STOCK10_MIN_TURN), key=lambda s: (-turn[s], s))
    report.ranks.update({s: n + 1 for n, s in enumerate(line)})
    if len(line) < STOCK10_TOP:
        report.errors.append(f"самые торгуемые акции не посчитаны: с оборотом Yahoo {len(line)} — новых входов нет")
        report.ranks.clear()


def load_views(cfg: ModuleConfig, report: CycleReport, cache: StockCandleCache | None = None,
               cap: CapUniverse | None = None, klines: KlineCache | None = None) -> dict[str, SymbolView]:
    if cfg.asset == "crypto" and cfg.universe == "listings":
        return load_listing_views(cfg, report, klines)
    if cfg.asset == "crypto" and cfg.universe == "unlocks":
        return load_unlock_views(cfg, report, klines)
    if cfg.asset == "crypto" and cfg.universe == "cap100":
        return load_cap_views(cfg, report, cap or CapUniverse(), klines)
    if cfg.asset == "crypto" and cfg.universe == "turn20":
        return load_turn_views(cfg, report, klines)
    if cfg.asset == "crypto" and cfg.universe == "turn100":
        return load_turn100_views(cfg, report, klines)
    if cfg.asset == "crypto" and cfg.universe == "strong20":
        return load_strong_views(cfg, report, klines)
    if cfg.asset == "crypto":
        loaders = {s: (lambda s=s: bybit_candles(s, cfg.interval, cfg.bar_ms)) for s in (("BTC",) if cfg.universe == "btc" else CRYPTO_MAJORS)}
    elif cfg.candle_source == "bybit":
        loaders = {s: (lambda s=s: bybit_candles(s, "D", cfg.bar_ms)) for s in young_symbols(cache)}
    elif cfg.region == "asia":
        get = cache.get if cache is not None else stock_candles
        loaders = {s: (lambda y=y: get(y, ASIA_CLOSE_UTC_HOUR)) for s, (y, _) in ASIA_STOCKS.items()}
    else:
        load_stock = cache.get if cache is not None else stock_candles
        loaders = {s: (lambda y=y: load_stock(y)) for s, y in stock_universe(STOCK_TICKER_MAP_FILE).items()}
    views: dict[str, SymbolView] = {}
    kinds: dict[str, str] = {}
    for sym, load in loaders.items():
        try:
            candles = load()
            closed = asia_in_usd(sym, candles.closed) if cfg.region == "asia" and candles.closed else candles.closed
        except Exception as e:
            report.errors.append(f"{sym}: {e}")
            continue
        if len(closed) <= cfg.entry_n + EMA_FAST:
            report.errors.append(f"{sym}: мало истории ({len(closed)} баров)")
            continue
        if (cfg.asset == "stock" and cfg.candle_source == "yahoo" and cfg.region == "us"
                and not prices_match(closed[-1].c, exchange_price(sym), PRICE_MATCH_TOLERANCE)):
            report.errors.append(f"{sym}: цена Yahoo не сверилась с Bybit — без новых входов")
            report.blocked.add(sym)         # открытые позиции продолжают вестись
        views[sym], kinds[sym] = SymbolView.build(sym, closed, candles.forming, candles.turnover), candles.kind
    if cfg.universe == "stock10":
        rank_stocks(views, kinds, report)
    return views


def bar_after(view: SymbolView, ts: int) -> Bar | None:
    """Первый бар после ts: закрытый или формирующийся (его open уже известен)."""
    for b in view.bars:
        if b.t > ts:
            return b
    if view.forming is not None and view.forming.t > ts:
        return view.forming
    return None


# ───────────────────────── шаги цикла ─────────────────────────

def fill_pending(cfg: ModuleConfig, views: dict[str, SymbolView], balance: float,
                 report: CycleReport) -> list[Position]:
    filled = []
    for pos in journal.load_positions(cfg.name, ("pending",)):
        view = views.get(pos.symbol)
        bar = bar_after(view, pos.signal_ts) if view else None
        if bar is None:
            continue
        fill_entry(pos, bar, balance, cfg)
        if pos.status != "open":                 # стоп сигнала за ценой входа — сделки нет
            journal.save_position(pos)
            report.signals.append(pos)
            continue
        record_quote(pos, at_exit=False)
        journal.save_position(pos)
        report.opened.append(pos)
        filled.append(pos)
    return filled


def check_split(pos: Position, view: SymbolView, report: CycleReport) -> None:
    """Акции: история Yahoo пересчитана после сплита / консолидации — вход против close сигнального бара ≈ k или 1 / k
    → позиция переводится в новые цены (иначе ложный стоп или стоп, который не сработает; BITO 1:2, 19.11.2026)."""
    k = view.index_of(pos.signal_ts)
    f = split_factor(pos.entry, view.bars[k].c) if k is not None and pos.entry else None
    if f is None:
        return
    apply_split(pos, f)
    report.notes.append(f"✂️ {pos.symbol}: {'сплит' if f > 1 else 'консолидация'} (цены ×{1 / f:g}) — вход, стоп и "
                        f"объём позиции пересчитаны: вход {_fmt_px(pos.entry)}, стоп {_fmt_px(pos.stop)}")
    if pos.real_status in real.LIVE:
        report.notes.append(real.split_real_leg(pos, f))


def advance_open(cfg: ModuleConfig, views: dict[str, SymbolView], report: CycleReport) -> None:
    for pos in journal.load_positions(cfg.name, ("open",)):
        view = views.get(pos.symbol)
        if view is None:
            continue
        if cfg.asset != "crypto":
            check_split(pos, view, report)
        for j, bar in enumerate(view.bars):
            if bar.t < pos.entry_ts or (pos.last_bar_ts is not None and bar.t <= pos.last_bar_ts):
                continue
            if apply_bar(pos, view, j, cfg):
                record_quote(pos, at_exit=True)
                settle_position_funding(pos, report)
                journal.close_position(pos, pos.pnl_usd)          # сделка и баланс — одной транзакцией
                journal.set_cursor(cfg.name, pos.symbol, bar.t)   # нет входа на баре выхода
                report.closed.append(pos)
                break
        journal.save_position(pos)


def watched(cfg: ModuleConfig) -> bool:
    """Минутная проверка стопа — модули на свечах Bybit (крипта, токены акций на дневках Bybit); у модулей на дневках Yahoo
    цена модели не равна цене токена — их стоп проверяется по-прежнему на закрытии бара."""
    return cfg.asset == "crypto" or cfg.candle_source == "bybit"


def watch_window(pos: Position, cfg: ModuleConfig, now_ms: int) -> tuple[int, int] | None:
    """Окно минут для проверки стопа: только текущий бар модуля и только если все прошлые бары уже применены циклом модуля
    (иначе стоп / выход по времени на закрытом баре решает apply_bar — как бэктест). None — проверять нечего."""
    bar_start = now_ms // cfg.bar_ms * cfg.bar_ms
    applied_until = pos.entry_ts if pos.last_bar_ts is None else pos.last_bar_ts + cfg.bar_ms
    if pos.entry_ts is None or pos.stop is None or applied_until != bar_start:
        return None
    start = max(bar_start, (pos.watch_ts or 0) + MINUTE_MS)
    return (start, now_ms) if start + MINUTE_MS <= now_ms else None


def close_by_minute(pos: Position, hit: StopHit, cfg: ModuleConfig, report: CycleReport) -> None:
    """Выход модели по стопу внутри бара — как apply_bar (цена, причина, бар выхода, курсор), плюс цена «по минутам»."""
    close_at(pos, hit.bar_ts, hit.price, hit.reason, cfg)
    pos.watch_ts = pos.stop_min_ts = hit.minute_ts
    pos.stop_min_price = hit.fill
    record_quote(pos, at_exit=True)
    settle_position_funding(pos, report)
    pos.r_min = r_at_price(pos, hit.fill, cfg)
    journal.close_position(pos, pos.pnl_usd)
    journal.set_cursor(cfg.name, pos.symbol, hit.bar_ts)          # нет входа на баре выхода
    report.closed.append(pos)


def watch_stops(cfg: ModuleConfig, now_ms: int, minutes_of: Callable[[str, int, int], list[Bar]]) -> CycleReport:
    """Стопы открытых DRY-позиций по закрытым минутам текущего бара. Позиции с живой REAL-ногой не трогаются: их стоп стоит
    на бирже, модель закрывает цикл модуля, как раньше."""
    report = CycleReport()
    for pos in journal.load_positions(cfg.name, ("open",)):
        window = None if pos.real_status in real.LIVE else watch_window(pos, cfg, now_ms)
        if window is None:
            continue
        try:
            minutes = minutes_of(pos.symbol, *window)
        except Exception as e:
            report.errors.append(f"{pos.symbol}: минуты не получены ({e})")
            continue
        if not minutes:
            continue
        hit = minute_stop_hit(pos, minutes, cfg.bar_ms)
        if hit is not None:
            close_by_minute(pos, hit, cfg, report)
            continue
        pos.watch_ts = minutes[-1].t
        journal.save_position(pos)
    return report


def record_quote(pos: Position, at_exit: bool) -> None:
    """Стакан Bybit в момент, когда модель открыла/закрыла сделку: реальный спред и премия токена к индексу для сверки
    с бэктестом. Сбой — поля пустые, модель не меняется."""
    q = market_quote(pos.symbol)
    if q is None:
        return
    if at_exit:
        pos.q_exit_ts, pos.q_exit_bid, pos.q_exit_ask, pos.q_exit_index = q.ts, q.bid, q.ask, q.index
    else:
        pos.q_entry_ts, pos.q_entry_bid, pos.q_entry_ask = q.ts, q.bid, q.ask
        pos.q_entry_index, pos.q_entry_funding = q.index, q.funding


def settle_position_funding(pos: Position, report: CycleReport) -> None:
    """Фандинг между входом и выходом; сбой загрузки — в ошибки цикла, сделка без фандинга (видно в журнале: funding_usd пусто)."""
    try:
        settle_funding(pos, funding_history(pos.symbol, pos.entry_ts, pos.exit_ts).rate)
    except Exception as e:
        report.errors.append(f"{pos.symbol}: фандинг не учтён ({e})")


def funding_filter_blocks(cfg: ModuleConfig, sym: str, direction: str, decision_ts: int,
                          report: CycleReport) -> bool:
    if cfg.funding_filter is None or direction != "LONG":
        return False
    try:
        f = funding_history(sym, decision_ts - FUNDING_LOOKBACK_MS, decision_ts - 1)
    except Exception as e:
        report.errors.append(f"{sym}: фильтр фандинга не проверен ({e}) — вход пропущен")
        return True
    return funding_blocks(cfg, direction, f.rate8h)


def cap_eligible(cfg: ModuleConfig, view: SymbolView, i: int, rank: int | None, liquid: bool | None = None) -> bool:
    """Вселенная cap100 — группа 1–100 панели раунда 36: место ≤ 100 в день сигнала, ≥ 90 дней истории, оборот ≥ $1 млн.
    4H: место и оборот — на день режима свечи по дневкам (liquid из load_cap_views)."""
    if cfg.universe == "turn20":                 # 320: место по обороту ≤ 20 (load_turn_views)
        return rank is not None and rank <= TURN_TOP_N
    if cfg.universe in ("turn100", "turn1m"):    # 423: место, оборот и ATR дня — turn100_pool; 433: оборот — load_tide
        return rank is not None and bool(liquid)
    if cfg.universe == "stock10":                # 452: rank_stocks
        return rank is not None and rank <= STOCK10_TOP
    if cfg.universe == "strong20":               # 453: load_strong_views
        return rank is not None
    if cfg.universe != "cap100":
        return True
    if rank is None or rank > CAP_TOP_N:
        return False
    return liquid_enough(view.turnover, i) if cfg.interval == "D" else bool(liquid)


def context_of(cfg: ModuleConfig, days: dict[str, str], day: str, view: SymbolView, i: int,
               report: CycleReport) -> SignalContext:
    """Рынок на день сигнала; режим накануне, длина режима и вселенная накануне — только входам с фиксированным выходом;
    шорту после листинга — день листинга монеты."""
    if cfg.strategy == "listing_short":
        ev = report.listings.get(view.symbol)
        return SignalContext(days.get(day), listed_day=ev.day if ev else None)
    if cfg.strategy == "unlock_short":
        ue = report.unlocks.get(view.symbol)
        return SignalContext(days.get(day), unlock_day=ue.day if ue else None)
    if cfg.strategy == "bounce_short":          # 320: режим BTC накануне дня сигнала
        return signal_context(days, day)
    if cfg.strategy not in FIXED_EXIT_STRATEGIES:
        return SignalContext(days.get(day))
    eligible_prev = i > 0 and cap_eligible(cfg, view, i - 1, report.ranks_prev.get(view.symbol))
    return signal_context(days, day, eligible_prev)


def find_signals(cfg: ModuleConfig, views: dict[str, SymbolView], markets: dict[str, dict[str, str]],
                 report: CycleReport) -> list[Position]:
    active = {p.symbol for p in journal.load_positions(cfg.name, ("open", "pending"))}
    candidates: list[tuple[float, Position]] = []
    for sym, view in views.items():
        i = len(view.bars) - 1
        bar = view.bars[i]
        cursor = journal.get_cursor(cfg.name, sym)
        report.cursors.append((sym, bar.t))     # курсор — после записи сделок (аудит Qwen 25.11: сбой не теряет сигнал)
        first_seen = cursor is None and cfg.universe not in (*EVENT_UNIVERSES, "turn20", "strong20")   # turn20: топ меняется   # монета приходит в день события
        skip = ("позиция открыта" if sym in active else "без новых входов (цена)" if sym in report.blocked
                else "первое появление" if first_seen else "бар уже просмотрен" if cursor is not None and cursor >= bar.t
                else None)
        if skip:
            report.reasons[skip] += 1
            continue
        if not cap_eligible(cfg, view, i, report.ranks.get(sym), report.liquid.get(sym)):
            report.reasons["место / оборот / история"] += 1
            continue
        ctx = context_of(cfg, markets[market_of(cfg, sym)], regime_day(bar, cfg.interval), view, i, report)
        direction = allowed_direction(cfg, ctx.today)
        if not direction:
            report.reasons["режим рынка не разрешает"] += 1
        elif not detect_signal(view, i, cfg, direction, ctx):
            report.reasons["нет сетапа"] += 1
        elif funding_filter_blocks(cfg, sym, direction, bar.t + cfg.bar_ms, report):
            report.reasons["фандинг"] += 1
        else:
            stop = signal_stop(view, i, cfg)
            pos = Position(cfg.name, sym, direction, "pending", bar.t, signal_atr(view, i, cfg) or 0.0,
                           momentum(view, i), ext_price_signal=exchange_price(sym), stop_signal=stop,
                           rank=report.ranks.get(sym))
            if cfg.strategy == "listing_short":
                label_listing(pos, view, i, report.listings[sym])
            if cfg.strategy == "unlock_short":
                pos.unlock_share = report.unlocks[sym].share
            # 423: мест меньше, чем сигналов, — первыми самые оборотистые, как в исследовании
            first = -float(pos.rank) if cfg.universe in ("turn100", "turn1m", "stock10", "strong20") and pos.rank else signal_priority(view, i, cfg)
            candidates.append((first, pos))
    for _, pos in candidates:                    # метка «толпа» (117): все сигналы бара до лимита мест
        pos.crowd = len(candidates)
    slots = max(0, cfg.max_positions - len(active))
    if cfg.daily_cap is not None:
        slots = min(slots, cfg.daily_cap)
    ranked = sorted(candidates, key=lambda x: (cfg.same_exposure and exposure_of(x[1].symbol) != x[1].symbol, -x[0]))
    chosen = take_slots([p for _, p in ranked], slots, active, cfg.same_exposure)
    if len(candidates) > len(chosen):
        report.reasons["сигнал, но нет места"] += len(candidates) - len(chosen)
    report.signals.extend(chosen)
    return chosen


SCAN_FILE = "scan_reasons.json"
_SCAN_LOCK = threading.Lock()


def save_reasons(name: str, rep: CycleReport) -> None:
    """Последний цикл модуля: причины отсева, сигналы, режим — state_path(scan_reasons.json). Только справка (аудит 14.12,
    п. 7.1): ошибка записи не мешает циклу."""
    try:
        with _SCAN_LOCK:
            path = Path(state_path(SCAN_FILE))
            data = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
            data[name] = {"ts": int(time.time() * 1000), "regime": rep.regime, "signals": len(rep.signals),
                          "opened": len(rep.opened), "errors": len(rep.errors), "reasons": dict(rep.reasons)}
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
            tmp.replace(path)
    except Exception:  # noqa: BLE001 — справка не должна ронять цикл
        pass


def label_listing(pos: Position, view: SymbolView, i: int, ev: listings.ListingEvent) -> None:
    """Метки 150g: биржа листинга и рост дня листинга (close L / close L−1 − 1)."""
    pos.listing_ex = ev.exchange
    prev = view.bars[i - 1].c if i > 0 else 0.0
    pos.pump_l = view.bars[i].c / prev - 1 if prev > 0 else None


def label_entries(cfg: ModuleConfig, chosen: list[Position], views: dict[str, SymbolView],
                  report: CycleReport) -> None:
    """Метки DRY-пакета 3.11 у сделок крипты: состояние монеты и BTC накануне дня входа, сжатие в 10 дней до входа;
    у дневных модулей (115) — оборот 7/30 и доля альтов выше EMA50; у всех (121) — доля лонгов и премия перпа Bybit.
    Сбой загрузки — метки пустые, сделка не меняется."""
    if cfg.asset == "stock" and chosen and cfg.market_symbol:
        label_market_e200(cfg, chosen, report)
    if cfg.asset != "crypto" or not chosen:
        return
    try:
        btc = bybit_candles("BTC", "D", DAY_MS).closed
    except Exception as e:
        report.errors.append(f"метки: дневки BTC не загружены ({e})")
        btc = []
    universe = [(v.bars, v.ema50) for v in views.values()] if cfg.interval == "D" else []
    for pos in chosen:
        entry_day = datetime.fromtimestamp((pos.signal_ts + cfg.bar_ms) / 1000, tz=timezone.utc).date().isoformat()
        try:
            if cfg.interval == "D":
                view = views[pos.symbol]
                pos.turn7_30 = turnover_ratio(view.bars, view.turnover, entry_day)
                pos.alt_breadth50 = breadth_above(universe, entry_day)
            d1 = views[pos.symbol].bars if cfg.interval == "D" else bybit_candles(pos.symbol, "D", DAY_MS).closed
            pos.coin_state, pos.squeeze10 = coin_labels(d1, entry_day, SQUEEZE_ATR_PCT, SQUEEZE_ATR_RANK,
                                                        SQUEEZE_LOOKBACK_DAYS)
            pos.rise90 = rise_from_low(d1, entry_day)
            if btc:
                pos.btc_state, pos.btc_drop30 = btc_labels(btc, entry_day)
                pos.btc_from_max365 = from_max_close(btc, entry_day)
                pos.btc_e200_atr = from_ema200_atr(btc, entry_day)
                pos.btc_bull_days = days_after_bull(btc, entry_day)
        except Exception as e:
            report.errors.append(f"{pos.symbol}: метки не посчитаны ({e})")
        day_before = (pos.signal_ts + cfg.bar_ms) // DAY_MS * DAY_MS - DAY_MS
        pos.long_share, pos.perp_premium = crowd_positioning(pos.symbol, day_before)


def market_e200(closed: list, day: str) -> float | None:
    """Close индекса от его EMA200 на последний бар не позже day (None — мало истории)."""
    from breakout.indicators import ema
    bars = [b for b in closed if b.day <= day]
    e = ema([b.c for b in bars], EMA_SLOW)
    return bars[-1].c / e[-1] - 1 if bars and e and e[-1] else None


def label_market_e200(cfg: ModuleConfig, chosen: list[Position], report: CycleReport) -> None:
    """318c: метка «индекс рынка (QQQ) от EMA200» в день сигнала; сбой — метка пустая, сделка не меняется."""
    try:
        closed = stock_candles(cfg.market_symbol).closed
    except Exception as e:
        report.errors.append(f"метка QQQ / EMA200 не посчитана ({e})")
        return
    for pos in chosen:
        day = datetime.fromtimestamp(pos.signal_ts / 1000, tz=timezone.utc).date().isoformat()
        pos.mkt_e200 = market_e200(closed, day)


def register_signals(cfg: ModuleConfig, chosen: list[Position], views: dict[str, SymbolView],
                     balance: float, report: CycleReport) -> None:
    for pos in chosen:
        if cfg.entry_at_signal and pos.ext_price_signal:     # акции: сразу по цене Bybit (раунд 12D)
            fill_entry_at(pos, pos.ext_price_signal, int(time.time() * 1000), balance, cfg)
        else:                                    # крипта: open формирующегося бара уже известен;
            bar = bar_after(views[pos.symbol], pos.signal_ts)   # акции без цены Bybit — open следующего дня
            if bar is not None:
                fill_entry(pos, bar, balance, cfg)
        if pos.status == "open":
            record_quote(pos, at_exit=False)
            report.opened.append(pos)
        journal.save_position(pos)


def run_cycle(cfg: ModuleConfig, cache: StockCandleCache | None = None, cap: CapUniverse | None = None,
              klines: KlineCache | None = None) -> CycleReport:
    report = CycleReport()
    if cfg.regime_kind in ("tide", "btc_month"):   # 433: рынок считается по тем же монетам
        markets, views = (load_tide if cfg.interval == "D" else load_tide_4h)(cfg, report)
    else:
        markets = load_markets(cfg)
        views = load_views(cfg, report, cache, cap, klines)
    report.regime = regime_label(markets)
    real.note_market(cfg, markets)
    balance = journal.get_state(cfg.name).balance
    fill_pending(cfg, views, balance, report)
    advance_open(cfg, views, report)
    balance = journal.get_state(cfg.name).balance
    chosen = find_signals(cfg, views, markets, report)
    label_entries(cfg, chosen, views, report)
    register_signals(cfg, chosen, views, balance, report)
    commit_cursors(cfg, report)
    real.note_cross(cfg, views)
    real.note_dip(cfg, views, report.ranks)
    real.note_strong(cfg, views, report.ranks, report.regime)
    return report


def commit_cursors(cfg: ModuleConfig, report: CycleReport) -> None:
    for sym, t in report.cursors:
        journal.set_cursor(cfg.name, sym, t)


# ───────────────────────── уведомления ─────────────────────────

def _fmt_px(x: float | None) -> str:
    return "—" if x is None else f"{x:.6g}"


def _labels_text(p: Position) -> str:
    """Метки DRY-пакета в уведомлении о входе: место в топе, монета и BTC накануне, сжатие."""
    parts = []
    if p.rank is not None:
        parts.append(f"место {p.rank}")
    if p.coin_state:
        parts.append(f"монета {p.coin_state}")
    if p.rise90 is not None and p.direction == "LONG":
        parts.append(f"от дна 90 дн. {100 * p.rise90:+.0f}%")
    if p.btc_state:
        real_pullback = " (настоящий откат)" if p.btc_drop30 is not None and p.btc_drop30 <= -2 else ""
        parts.append(f"BTC {p.btc_state}{real_pullback}")
    if p.squeeze10:
        parts.append("было сжатие")
    if p.turn7_30 is not None:
        parts.append(f"оборот 7/30 {p.turn7_30:.2f}")
    if p.alt_breadth50 is not None:
        parts.append(f"альтов выше EMA50 {p.alt_breadth50:.0f}%")
    if p.crowd is not None:
        parts.append(f"сигналов модуля на баре {p.crowd}")
    if p.long_share is not None:
        parts.append(f"доля лонгов {100 * p.long_share:.0f}%")
    if p.perp_premium is not None:
        parts.append(f"премия перпа {p.perp_premium:+.3f}%")
    if p.listing_ex:
        pump = f", рост дня листинга {100 * p.pump_l:+.1f}%" if p.pump_l is not None else ""
        parts.append(f"листинг {p.listing_ex}{pump}")
    if p.unlock_share is not None:
        parts.append(f"разлок {100 * p.unlock_share:.1f}% предложения")
    if p.mkt_e200 is not None:
        parts.append(f"QQQ от EMA200 {100 * p.mkt_e200:+.1f}% ({'мелкий' if p.mkt_e200 >= 0 else 'глубокий'} откат, 318c)")
    return (" | " + ", ".join(parts)) if parts else ""


def _minute_text(p: Position) -> str:
    """Выход по минутной проверке стопа: время пробоя и цена «по минутам» (хуже стопа — если минута открылась за ним)."""
    if p.stop_min_ts is None:
        return ""
    at = datetime.fromtimestamp(p.stop_min_ts / 1000, tz=timezone.utc).strftime("%d.%m %H:%M UTC")
    if p.stop_min_price == p.exit_price:
        return f" | стоп пробит {at}"
    return f" | стоп пробит {at}, по минутам @ {_fmt_px(p.stop_min_price)} R={p.r_min:+.2f}"


def format_report(cfg: ModuleConfig, rep: CycleReport) -> str | None:
    lines = []
    opened_ids = {id(p) for p in rep.opened}
    for p in rep.signals:
        if id(p) not in opened_ids and p.status == "pending":
            lines.append(f"⚪ сигнал {p.direction} {p.symbol} — вход по открытию следующего бара")
    for p in rep.opened:
        lines.append(f"{SIDE_MARK[p.direction]} вход {p.symbol} @ {_fmt_px(p.entry)} | стоп {_fmt_px(p.stop)} "
                     f"| риск ${p.risk_cash:.2f}{_labels_text(p)}")
    for p in rep.signals:
        if p.status == "cancelled":
            lines.append(f"⚪ сигнал {p.direction} {p.symbol} отменён: стоп {_fmt_px(p.stop_signal)} за ценой входа "
                         f"{_fmt_px(p.entry)} (гэп)")
    for p in rep.closed:
        mark = "✅" if p.pnl_usd > 0 else "❌"
        lines.append(f"{mark} выход {SIDE_MARK[p.direction]} {p.symbol} @ {_fmt_px(p.exit_price)} ({p.exit_reason}) "
                     f"| R={p.r_net:+.2f} | ${p.pnl_usd:+.2f}{_minute_text(p)}")
    lines += rep.notes
    if not lines:
        return None
    return f"<b>{cfg.name}</b> (DRY) режим {rep.regime}\n" + "\n".join(lines)


# ───────────────────────── расписание ─────────────────────────

def _daily_due(last_run: datetime, now: datetime, hour_minute: tuple[int, int]) -> bool:
    """Раз в сутки после заданного времени UTC: запуск раньше (рестарт) не отменяет прогон после закрытия."""
    run_at = now.replace(hour=hour_minute[0], minute=hour_minute[1], second=0, microsecond=0)
    return now >= run_at and last_run < run_at


def _bar_due(last_run: datetime, now: datetime, bar_ms: int, after_min: int) -> bool:
    """Раз за бар, через after_min минут после закрытия предыдущего (рестарт внутри бара повтора не даёт)."""
    start = int(now.timestamp() * 1000) // bar_ms * bar_ms
    run_at = datetime.fromtimestamp(start / 1000, tz=timezone.utc) + timedelta(minutes=after_min)
    return now >= run_at and last_run < run_at


def is_due(cfg: ModuleConfig, last_run: datetime | None, now: datetime) -> bool:
    if last_run is None:
        return True
    if cfg.asset == "crypto":                          # раз за бар, сразу после его закрытия
        if cfg.interval == "D":
            return _daily_due(last_run, now, BYBIT_DAILY_RUN_UTC)
        return _bar_due(last_run, now, cfg.bar_ms, BAR_RUN_AFTER_MIN)
    if cfg.candle_source == "bybit":                  # токены торгуются и в выходные
        return _daily_due(last_run, now, BYBIT_DAILY_RUN_UTC)
    if now.weekday() >= 5:
        return False
    return _daily_due(last_run, now, ASIA_RUN_AFTER_UTC if cfg.region == "asia" else STOCK_RUN_AFTER_UTC)


def _run_module(cfg: ModuleConfig, send: SendFn, log, client: BybitClient,
                cache: StockCandleCache | None = None, cap: CapUniverse | None = None,
                klines: KlineCache | None = None) -> bool:
    """Цикл модели и REAL-нога. → False, если цикл модели упал (повтор через CYCLE_RETRY_MIN)."""
    state = journal.get_state(cfg.name)
    if not state.enabled:
        return True
    try:
        rep = run_cycle(cfg, cache, cap, klines)
    except Exception as e:
        log.error(f"[BREAKOUT] {cfg.name}: цикл упал: {e}", exc_info=True)
        journal.record_run(cfg.name, None, str(e)[:500])
        return False
    err = (f"пропущено {len(rep.errors)}: " + "; ".join(rep.errors[:5])) if rep.errors else None
    journal.record_run(cfg.name, rep.regime, err)
    save_reasons(cfg.name, rep)
    why = ", ".join(f"{k} {v}" for k, v in rep.reasons.most_common() if k != "бар уже просмотрен")
    log.info(f"[BREAKOUT] {cfg.name}: режим {rep.regime}, сигналов {len(rep.signals)}, "
             f"входов {len(rep.opened)}, выходов {len(rep.closed)}, ошибок данных {len(rep.errors)}"
             + (f" | отсев: {why}" if why else ""))
    text = format_report(cfg, rep)
    if text and state.chat_id:
        send(state.chat_id, text)
    if real.module_active(cfg.name):
        _run_real(cfg, rep.opened, send, log, client)
    return True


def _watch_module(cfg: ModuleConfig, send: SendFn, log) -> None:
    """Минутная проверка стопов модуля: уведомление о выходах сразу, а не на закрытии бара."""
    state = journal.get_state(cfg.name)
    if not state.enabled:
        return
    rep = watch_stops(cfg, int(time.time() * 1000), minute_bars)
    rep.regime = state.last_regime
    for err in rep.errors:
        log.warning(f"[BREAKOUT] {cfg.name}: стоп по минутам — {err}")
    if rep.closed:
        log.info(f"[BREAKOUT] {cfg.name}: стоп по минутам, выходов {len(rep.closed)}")
    text = format_report(cfg, rep)
    if text and state.chat_id:
        send(state.chat_id, text)


def _run_real(cfg: ModuleConfig, opened: list[Position], send: SendFn, log, client: BybitClient) -> None:
    """REAL-нога после цикла модели (или сверка без новых входов). Сбой REAL не останавливает модель."""
    chat = journal.get_state(cfg.name).chat_id
    try:
        text = real.sync_module(cfg, opened, client).text(cfg.name)
    except Exception as e:
        log.error(f"[BREAKOUT] {cfg.name}: REAL упал: {e}", exc_info=True)
        text = f"🚨 <b>{cfg.name}</b> REAL: ошибка шага — {str(e)[:300]}. Стопы на бирже остаются, проверь /breakout real"
    if text and chat:
        send_long(send, chat, text)


def grid_book_ok() -> None:
    from breakout import grid_real
    grid_real.load_book()


def _guard_failed(e: Exception) -> str | None:
    """Отметка «автостоп не проверен» (входы REAL ждут) → текст тревоги при первом сбое; если не пишется и журнал —
    тревога каждую сверку (лучше повтор, чем тишина)."""
    try:
        first = not journal.account_get("guard_failed")
        if first:
            journal.account_set("guard_failed", now_text())
    except Exception:
        first = True
    return (f"⚠️ BREAKOUT REAL: автостоп счёта не проверен ({str(e)[:200]}). Новые REAL-входы ждут успешной "
            f"проверки, стопы на бирже остаются.") if first else None


def send_long(send: SendFn, chat: int, text: str, limit: int = 3500) -> None:
    """Тревоги REAL — частями по строкам до limit символов (аудит Qwen 25.11: 60 ног в одном сообщении > 4096 —
    Telegram отвергнет, и владелец не узнает об автостопе)."""
    part = ""
    for line in text.split("\n"):
        if part and len(part) + 1 + len(line) > limit:
            send(chat, part)
            part = ""
        part = f"{part}\n{line}" if part else line[:limit]
    if part:
        send(chat, part)


def _real_guard(send: SendFn, log, client: BybitClient) -> None:
    """Каждые REAL_SYNC_MINUTES: автостоп счёта и сверка модулей с открытыми REAL-ногами."""
    chats = {journal.get_state(m).chat_id for m in real.all_real_modules()} - {None}   # и чаты сеток (Qwen 25.11)
    try:                                    # аудит Qwen: сбой до проверки (битый файл сеток, SQLite) — тоже fail-closed
        note = real.reminder()
        if note:
            for chat in chats:
                send(chat, note)
        if not real.guard_needed():
            return
        grid_book_ok()                      # битый файл REAL-сеток — тоже «автостоп не проверен» (Qwen 25.11)
        alarm = real.check_kill(client)
        journal.account_set("guard_failed", "")
    except Exception as e:                  # аудит v9: не проверили автостоп — новые REAL-входы ждут (fail-closed)
        log.error(f"[BREAKOUT] автостоп не проверен: {e}", exc_info=True)
        alarm = _guard_failed(e)
    if alarm:
        for chat in chats:
            send_long(send, chat, alarm)
    for name, cfg in MODULES.items():
        if real.module_active(name):
            _run_real(cfg, [], send, log, client)
    try:
        text = real.sync_grids(client).text("СЕТКИ")
    except Exception as e:
        log.error(f"[BREAKOUT] REAL-сетки: {e}", exc_info=True)
        text = f"🚨 REAL-сетки: ошибка шага — {str(e)[:300]}. Стопы на бирже остаются, проверь /breakout real"
    if text:
        for chat in chats:
            send_long(send, chat, text)


def now_text() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="minutes")


def _step(log, what: str, fn, *args) -> object:
    """Шаг цикла: исключение (SQLite, сеть, Telegram) логируется и не убивает поток (аудит v9)."""
    try:
        return fn(*args)
    except Exception as e:
        log.error(f"[BREAKOUT] {what}: {e}", exc_info=True)
        return None


def _loop(send: SendFn, log) -> None:
    client = BybitClient()
    cache = StockCandleCache()
    cap = CapUniverse()
    klines = KlineCache()
    ladder_deps = ladder_runner.LadderDeps.live(cap)
    b_deps = basket_deps(cap, ladder_deps)
    r_deps = rebound_deps(cap, ladder_deps)
    s_deps = shortgrid_deps(cap, ladder_deps)
    x_deps = xsec_deps(ladder_deps)
    sg_deps = stockgrid_deps(cache, ladder_deps)
    hourly = [(c.name, c.run_after_min, lambda c=c: rebound.run_cycle(c, r_deps)) for c in REBOUNDS.values()]
    hourly += [(c.name, c.run_after_min, lambda c=c: short_grid.run_cycle(c, s_deps)) for c in SHORT_GRIDS.values()]
    lg_deps = longgrid_deps(cap, ladder_deps)
    hourly += [(c.name, c.run_after_min, lambda c=c: long_grid.run_cycle(c, lg_deps)) for c in LONG_GRIDS.values()]
    tg_deps = trendgrid_deps(ladder_deps)
    hourly += [(c.name, c.run_after_min, lambda c=c: trend_grid.run_cycle(c, tg_deps)) for c in TREND_GRIDS.values()]
    pv_deps = proval.ProvalDeps(ladder_deps.hourly, ladder_deps.daily, ladder_deps.funding, ladder_deps.now_ms)
    hourly += [(c.name, c.run_after_min, lambda c=c: proval.run_cycle(c, pv_deps)) for c in PROVALS.values()]
    p_deps = pump_deps(ladder_deps)
    hourly += [(c.name, c.run_after_min, lambda c=c: pump.run_cycle(c, p_deps)) for c in PUMPS.values()]
    last_run: dict[str, datetime] = {}
    retry_at: dict[str, datetime] = {}
    last_guard = 0.0
    last_watch = 0.0
    while True:
        now = datetime.now(timezone.utc)
        _step(log, "heartbeat", journal.account_set, "heartbeat", now_text())
        if time.time() - last_guard >= REAL_SYNC_MINUTES * 60:
            last_guard = time.time()
            _step(log, "REAL-сверка", _real_guard, send, log, client)
        for name, cfg in MODULES.items():
            if now < retry_at.get(name, now) or not is_due(cfg, last_run.get(name), now):
                continue
            before, last_run[name] = last_run.get(name), now
            if _step(log, name, _run_module, cfg, send, log, client, cache, cap, klines) is False:
                last_run[name] = before
                retry_at[name] = now + timedelta(minutes=CYCLE_RETRY_MIN)
        if time.time() - last_watch >= STOP_WATCH_MINUTES * 60:
            last_watch = time.time()
            for name, cfg in MODULES.items():
                if watched(cfg):
                    _step(log, f"{name} стоп по минутам", _watch_module, cfg, send, log)
        for name, lcfg in LADDERS.items():
            if ladder_runner.is_due(lcfg, last_run.get(name), now):
                last_run[name] = now
                _step(log, name, ladder_runner.run_module, lcfg, send, log, ladder_deps)
        for name, bcfg in BASKETS.items():
            if last_run.get(name) is None or _daily_due(last_run[name], now, bcfg.run_utc):
                last_run[name] = now
                _step(log, name, run_basket, bcfg, send, log, b_deps)
        for name, xcfg in STOCK_XSECS.items():
            if last_run.get(name) is None or _daily_due(last_run[name], now, xcfg.run_utc):
                last_run[name] = now
                _step(log, name, run_hourly, name, lambda c=xcfg: stock_xsec.run_cycle(c, x_deps), send, log)
        for name, gcfg in STOCK_GRIDS.items():
            if last_run.get(name) is None or _daily_due(last_run[name], now, gcfg.run_utc):
                last_run[name] = now
                _step(log, name, run_hourly, name, lambda c=gcfg: stock_grid.run_cycle(c, sg_deps), send, log)
        for name, after_min, cycle in hourly:
            if last_run.get(name) is None or _bar_due(last_run[name], now, rebound.HOUR, after_min):
                last_run[name] = now
                _step(log, name, run_hourly, name, cycle, send, log)
        time.sleep(LOOP_SECONDS)


def basket_deps(cap: CapUniverse, ladder_deps: ladder_runner.LadderDeps) -> basket.BasketDeps:
    return basket.BasketDeps(ladder_deps.daily, ladder_deps.funding, cap,
                             lambda: load_index("BTC", True, kind="state4"), ladder_deps.now_ms)


def run_basket(cfg: BasketConfig, send: SendFn, log, deps: basket.BasketDeps) -> None:
    """Цикл корзины: переоценка дня, в воскресенье — пересборка; отчёт — при пересборке."""
    state = journal.get_state(cfg.name)
    if not state.enabled:
        return
    try:
        rep = basket.run_cycle(cfg, deps)
    except Exception as e:
        log.error(f"[BREAKOUT] {cfg.name}: цикл упал: {e}", exc_info=True)
        journal.record_run(cfg.name, None, str(e)[:500])
        return
    err = (f"пропущено {len(rep.errors)}: " + "; ".join(rep.errors[:5])) if rep.errors else None
    journal.record_run(cfg.name, rep.regime, err)
    if rep.lines and state.chat_id:
        send(state.chat_id, f"<b>{cfg.name}</b> (DRY) пересборка\n" + "\n".join(rep.lines))


def rebound_deps(cap: CapUniverse, ladder_deps: ladder_runner.LadderDeps) -> rebound.ReboundDeps:
    return rebound.ReboundDeps(ladder_deps.hourly, ladder_deps.daily, cap, ladder_runner.grid_candidate,
                               ladder_deps.now_ms)


def shortgrid_deps(cap: CapUniverse, ladder_deps: ladder_runner.LadderDeps) -> short_grid.ShortGridDeps:
    return short_grid.ShortGridDeps(ladder_deps.hourly, ladder_deps.daily, cap, ladder_deps.now_ms)


def longgrid_deps(cap: CapUniverse, ladder_deps: ladder_runner.LadderDeps) -> long_grid.LongGridDeps:
    """Дневки и 4H — с кэшем до закрытия следующего бара (≈ 100 монет каждый час), часовки — как у сеток."""
    h4 = long_grid.BarCache(lambda s: bybit_klines(s, "240", long_grid.H4), long_grid.H4, ladder_deps.now_ms)
    d1 = long_grid.BarCache(ladder_deps.daily, long_grid.DAY, ladder_deps.now_ms)
    cfg = LONG_GRIDS["BREAKOUT_LONG_GRID_KPLUS"]
    places = TurnUniverse(cfg.places_file, places_skip) if cfg.universe == "turn" else cap
    return long_grid.LongGridDeps(ladder_deps.hourly, h4, d1, places, ladder_deps.now_ms)


def places_skip() -> set[str]:
    """Кого нет в списке мест по обороту: акции, стейблы, индексы и BTC."""
    from breakout.grid_avg import not_crypto
    return not_crypto() | {"BTC", "ETHBTC"}


def trendgrid_deps(ladder_deps: ladder_runner.LadderDeps) -> trend_grid.TrendGridDeps:
    """Свой кэш 4H и дневок (общий для двух модулей; держит только монеты живых сессий — память сервера); места до 300 —
    отдельные снимки CMC на 360 строк (у cap100 — 130)."""
    from breakout.universe import load_snapshot
    cap = CapUniverse(TREND_GRID_CAP_FILE, lambda day, f: load_snapshot(day, f, TREND_GRID_CAP_KEEP))
    h4 = long_grid.BarCache(lambda s: bybit_klines(s, "240", long_grid.H4), long_grid.H4, ladder_deps.now_ms)
    d1 = long_grid.BarCache(ladder_deps.daily, long_grid.DAY, ladder_deps.now_ms)
    alive: dict[str, set[str]] = {}

    def keep_only(module: str, syms: set[str]) -> None:
        alive[module] = syms
        need = set().union(*alive.values())
        for cache in (h4, d1):
            for sym in [x for x in cache.store if x not in need]:
                del cache.store[sym]
    return trend_grid.TrendGridDeps(h4, d1, cap, ladder_deps.now_ms, keep_only, ladder_deps.daily, live_real_shorts,
                                    minute_bars)


def minute_bars(sym: str, start: int, now: int) -> list[Bar]:
    """Закрытые минуты перпа Bybit (живое исполнение DRY-сеток, breakout/live_grid.py); свечи не хранятся."""
    return live_grid.minute_bars(bybit_public, sym, start, now)


def live_real_shorts() -> dict[str, int]:
    """Монеты с живыми REAL-шортами (ноги модулей и шорт-сетки) → время открытия, мс: правило «нет лонг-сетки на монете с
    REAL-шортом» (09.12; один аккаунт, one-way — позиции по монете сальдируются). Разрешены две стороны — правила нет."""
    if sides.allowed():
        return {}
    out: dict[str, int] = {}

    def put(symbol: str, ts: int) -> None:
        sym = symbol.removesuffix("USDT")
        out[sym] = min(out.get(sym, ts), ts)

    for module in MODULES:
        for pos in journal.load_real(module, real.LIVE):
            if pos.direction == "SHORT":
                put(pos.symbol, pos.real_entry_ts or pos.entry_ts or pos.signal_ts)
    for g in grid_real.live(grid_real.load_book()):
        if g.direction == "SHORT":
            put(g.symbol, g.start_ts)
    return out


def pump_deps(ladder_deps: ladder_runner.LadderDeps) -> pump.PumpDeps:
    return pump.PumpDeps(pump.live_tickers, ladder_deps.hourly, ladder_deps.daily, ladder_deps.funding, ladder_deps.now_ms)


def xsec_deps(ladder_deps: ladder_runner.LadderDeps) -> stock_xsec.XDeps:
    return stock_xsec.XDeps(lambda y: stock_candles(y).closed, lambda: stock_universe(STOCK_TICKER_MAP_FILE),
                            ladder_deps.funding)


def stockgrid_deps(cache: StockCandleCache, ladder_deps: ladder_runner.LadderDeps) -> stock_grid.StockGridDeps:
    """Дневки Yahoo через кеш прохода (те же тикеры, что у модулей акций), REAL-шорты — правило 09.12."""
    return stock_grid.StockGridDeps(lambda y: cache.get(y).closed, lambda: stock_universe(STOCK_TICKER_MAP_FILE),
                                    ladder_deps.now_ms, live_real_shorts, minute_bars)


def run_hourly(name: str, cycle: Callable[[], object], send: SendFn, log) -> None:
    """Цикл DRY-наблюдения вне журнала (REBOUNDS, SHORT_GRIDS — раз в час; STOCK_XSECS — раз в сутки): отчёт — строки rep.lines, ошибки данных — в журнал."""
    state = journal.get_state(name)
    if not state.enabled:
        return
    try:
        rep = cycle()
    except Exception as e:
        log.error(f"[BREAKOUT] {name}: цикл упал: {e}", exc_info=True)
        journal.record_run(name, None, str(e)[:500])
        return
    err = (f"пропущено {len(rep.errors)}: " + "; ".join(rep.errors[:5])) if rep.errors else None
    journal.record_run(name, None, err)
    if rep.lines and state.chat_id:
        send(state.chat_id, f"<b>{name}</b> (DRY)\n" + "\n".join(rep.lines))


def start_breakout(send: SendFn) -> threading.Thread:
    """Запуск подсистемы из main.py. Ошибки внутри цикла не роняют бота."""
    from core.config import log
    journal.init_db()
    thread = threading.Thread(target=_loop, args=(send, log), name="breakout", daemon=True)
    thread.start()
    live = [m for m in MODULES if journal.get_state(m).real]
    names = [*MODULES, *LADDERS, *BASKETS, *REBOUNDS, *SHORT_GRIDS, *LONG_GRIDS, *TREND_GRIDS, *PROVALS, *STOCK_XSECS, *PUMPS,
             *STOCK_GRIDS, *AVG_GRIDS, *NONSTOPS]
    log.info("[BREAKOUT] подсистема запущена: " + ", ".join(names)
             + (f" | REAL: {', '.join(live)}" if live else " | REAL выкл"))
    return thread
