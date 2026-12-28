"""
Свечи для BREAKOUT.

Крипта: D1/4H-бары Bybit (те же данные, что исполняются); последний бар Bybit
— формирующийся, он отделяется (его open нужен для входа сразу после сигнала).
Акции: дневные бары биржи через yfinance (только будние дни — как в тесте;
бары Bybit у акций включают выходные). Цены без авто-корректировки, чтобы
уровни входа/стопа были сопоставимы с ценой Bybit.
"""
from __future__ import annotations

import json
import logging
import math
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from breakout.indicators import Bar

BYBIT_LIMIT = 1000           # максимум Bybit за запрос: ~2.7 года D1 — EMA200 прогрета
RATE_LIMIT_CODES = frozenset({10006, 10018})   # Bybit: «Too many visits. Exceeded the API Rate Limit» / лимит IP
RETRY_DELAYS_S = (2.0, 5.0, 10.0)              # паузы перед повторами при лимите частоты или сбое сети
STOCK_HISTORY_PERIOD = "3y"
NYSE_CLOSE_UTC_HOUR = 21     # после 21:00 UTC дневной бар биржи считается закрытым
ASIA_CLOSE_UTC_HOUR = 8      # Сеул закрывается в 06:30 UTC, Гонконг — в 08:00 UTC


@dataclass
class Candles:
    closed: list[Bar]
    forming: Bar | None
    turnover: list[float] = field(default_factory=list)   # Yahoo: close × объём по барам, $ (452)
    kind: str = ""                                         # Yahoo: EQUITY — акция, ETF — фонд; пусто — не сказал (452)


def _day(ts_ms: int) -> str:
    return datetime.fromtimestamp(ts_ms / 1000, tz=timezone.utc).date().isoformat()


def rate_limited(data: dict) -> bool:
    msg = str(data.get("retMsg", ""))
    return data.get("retCode") in RATE_LIMIT_CODES or "Too many visits" in msg or "Rate Limit" in msg


def _http_get(path: str, params: dict, timeout: float) -> dict:
    import requests
    from market.market import BYBIT_PUBLIC, _throttle
    _throttle()                                  # общий для всех потоков бота интервал между запросами
    return requests.get(f"{BYBIT_PUBLIC}{path}", params=params, timeout=timeout).json()


def bybit_public(path: str, params: dict, what: str, timeout: float = 20.0,
                 get: Callable[[str, dict, float], dict] = _http_get,
                 sleep: Callable[[float], None] = time.sleep) -> dict:
    """Публичный GET Bybit: лимит частоты (retCode 10006 и т. п.) или сбой сети → пауза из RETRY_DELAYS_S и повтор;
    другая ошибка Bybit — RuntimeError сразу; не удалось и после всех повторов — RuntimeError с последней причиной."""
    last = ""
    for delay in (*RETRY_DELAYS_S, None):
        try:
            data = get(path, params, timeout)
        except (OSError, ValueError) as e:      # requests.RequestException — OSError; ответ не JSON — ValueError
            data, last = None, f"сеть: {e}"
        if data is not None:
            if data.get("retCode") == 0:
                return data
            if not rate_limited(data):
                raise RuntimeError(f"{what}: {data.get('retMsg')}")
            last = str(data.get("retMsg"))
        if delay is None:
            break
        sleep(delay)
    raise RuntimeError(f"{what}: {last} (после {len(RETRY_DELAYS_S)} повторов)")


def bybit_candles(symbol: str, interval: str, bar_ms: int) -> Candles:
    from market.market import fetch_bybit_klines
    raw = fetch_bybit_klines(symbol, interval, BYBIT_LIMIT)
    by_t = {int(k["t"]): k for k in raw}                # аудит Qwen 25.11: порядок от старых к новым, без повторов
    bars = [Bar(t, _day(t), k["o"], k["h"], k["l"], k["c"]) for t, k in sorted(by_t.items())]
    now_ms = int(time.time() * 1000)
    if bars and bars[-1].t + bar_ms > now_ms:
        return Candles(bars[:-1], bars[-1])
    return Candles(bars, None)


def instrument_kind(ticker: object) -> str:
    """Вид бумаги из ответа Yahoo на свечи. Свойство history_metadata само докачивает часовые свечи, поэтому берётся готовый ответ."""
    holder = getattr(ticker, "_price_history", None) or ticker
    meta = getattr(holder, "_history_metadata", None)
    return str(meta.get("instrumentType") or "") if isinstance(meta, dict) else ""


def stock_candles(yf_ticker: str, close_utc_hour: int = NYSE_CLOSE_UTC_HOUR) -> Candles:
    """Дневки биржи через yfinance; бар сегодняшнего дня берётся только после close_utc_hour (сессия закрыта)."""
    import yfinance as yf
    logging.getLogger("yfinance").setLevel(logging.CRITICAL)   # 404 по тикеру — штатный пропуск, не ошибка бота
    ticker = yf.Ticker(yf_ticker)
    df = ticker.history(period=STOCK_HISTORY_PERIOD, interval="1d", auto_adjust=False)
    now = datetime.now(timezone.utc)
    today = now.date().isoformat()
    bars: list[Bar] = []
    turnover: list[float] = []
    for idx, row in df.iterrows():
        day = f"{idx.year:04d}-{idx.month:02d}-{idx.day:02d}"
        if day == today and now.hour < close_utc_hour:
            continue                                  # сессия ещё идёт — бар не закрыт
        t = int(datetime(idx.year, idx.month, idx.day, tzinfo=timezone.utc).timestamp() * 1000)
        o, h, l, c = (float(row[k]) for k in ("Open", "High", "Low", "Close"))
        if all(math.isfinite(x) and x > 0 for x in (o, h, l, c)):   # аудит Qwen: NaN в o / h / l (приостановка) — мимо
            bars.append(Bar(t, day, o, h, l, c))
            volume = float(row.get("Volume", 0.0))
            turnover.append(c * volume if math.isfinite(volume) else 0.0)
    return Candles(bars, None, turnover, instrument_kind(ticker))


def scale_bars(bars: list[Bar], k: float) -> list[Bar]:
    """Пересчёт цен баров множителем (местная валюта биржи → цена токена в долларах): сигналы от него не зависят."""
    return [Bar(b.t, b.day, b.o * k, b.h * k, b.l * k, b.c * k) for b in bars]


def yahoo_symbol(ticker: str) -> str:
    """Тикер из карты → Yahoo: класс акции США через дефис (BRK.B → BRK-B), суффикс биржи остаётся (005930.KS, 8267.T)."""
    base, dot, suffix = ticker.rpartition(".")
    return f"{base}-{suffix}" if dot and base.isalpha() and len(suffix) == 1 else ticker


def stock_universe(ticker_map_file: str) -> dict[str, str]:
    """Токенизированные акции бота → тикер Yahoo (BRK.B → BRK-B), без исключённых."""
    from core.config import get_tokenized_stocks
    from breakout.config import STOCK_EXCLUDED, YAHOO_OVERRIDES
    mapping = json.loads(Path(ticker_map_file).read_text(encoding="utf-8"))
    out: dict[str, str] = {}
    for sym in sorted(get_tokenized_stocks()):
        if sym in STOCK_EXCLUDED:
            continue
        yf_sym = YAHOO_OVERRIDES.get(sym) or mapping.get(sym)
        if yf_sym:
            out[sym] = yahoo_symbol(yf_sym)
    return out


def stock_tokens_all(ticker_map_file: str) -> dict[str, str | None]:
    """Все токены акций бота без макро-перпов и крипто-токенов → тикер Yahoo; None — тикера нет или бумага вне модулей
    на дневках Yahoo."""
    from core.config import get_tokenized_stocks
    from breakout.config import CRYPTO_IN_STOCK_LIST, MACRO_TOKENS, STOCK_EXCLUDED, YAHOO_OVERRIDES
    mapping = json.loads(Path(ticker_map_file).read_text(encoding="utf-8"))
    out: dict[str, str | None] = {}
    for sym in sorted(get_tokenized_stocks()):
        if sym in MACRO_TOKENS or sym in CRYPTO_IN_STOCK_LIST:
            continue
        yf_sym = None if sym in STOCK_EXCLUDED else (YAHOO_OVERRIDES.get(sym) or mapping.get(sym))
        out[sym] = yahoo_symbol(yf_sym) if yf_sym else None
    return out


def prices_match(source_close: float, exchange: float | None, tolerance: float) -> bool:
    """Защита от подмены инструмента (например, CL у Yahoo — Colgate, а не нефть)."""
    if exchange is None or exchange <= 0:
        return False
    return abs(source_close / exchange - 1) <= tolerance


@dataclass
class FundingRates:
    ts: list[int]
    rate: list[float]       # ставка расчёта
    rate8h: list[float]     # приведённая к 8 ч


def funding_history(symbol: str, start_ms: int, end_ms: int) -> FundingRates:
    """Фандинг Bybit за (start_ms, end_ms], постранично от новых к старым."""
    rows: dict[int, float] = {}
    cursor = end_ms
    while cursor > start_ms:
        data = bybit_public("/v5/market/funding/history",
                            {"category": "linear", "symbol": f"{symbol}USDT", "endTime": cursor, "limit": 200},
                            f"фандинг {symbol}", 15.0)
        batch = data["result"]["list"]
        for x in batch:
            rows[int(x["fundingRateTimestamp"])] = float(x["fundingRate"])
        oldest = min((int(x["fundingRateTimestamp"]) for x in batch), default=start_ms)
        if not batch or len(batch) < 200 or oldest <= start_ms:
            break
        cursor = oldest - 1
    ts = sorted(t for t in rows if start_ms < t <= end_ms)
    rate = [rows[t] for t in ts]
    rate8h = [r * 8 / ((t - ts[k - 1]) / 3_600_000) if k and t > ts[k - 1] else r   # первая запись — как 8 ч
              for k, (t, r) in enumerate(zip(ts, rate))]
    return FundingRates(ts, rate, rate8h)


def exchange_price(symbol: str) -> float | None:
    """Последняя цена Bybit — телеметрия исполнения (не влияет на модель)."""
    try:
        from market.market import get_last_price
        return get_last_price(symbol)
    except Exception:
        return None


@dataclass(frozen=True)
class Quote:
    ts: int
    bid: float | None
    ask: float | None
    index: float | None
    funding: float | None       # ставка ближайшего расчёта


def _num(x: str | None) -> float | None:
    try:
        return float(x) if x not in (None, "") else None
    except ValueError:
        return None


def _public_once(path: str, params: dict) -> list:
    """Один публичный GET Bybit для телеметрии: сбой или ошибка — пустой список (без повторов и пауз)."""
    try:
        data = _http_get(path, params, 10.0)
    except Exception:                       # телеметрия: любой сбой (сеть, JSON, импорт) — нет данных
        return []
    return data.get("result", {}).get("list", []) if data.get("retCode") == 0 else []


def crowd_positioning(symbol: str, day_ms: int) -> tuple[float | None, float | None]:
    """Метки раунда 121 (телеметрия, на модель не влияют): (доля счетов в лонге на Bybit — снимок 1d с меткой не позже
    начала дня day_ms; премия перпа к индексу на закрытии дня day_ms, %). Нет данных — None."""
    params = {"category": "linear", "symbol": f"{symbol}USDT", "limit": 5}
    ratios = [x for x in _public_once("/v5/market/account-ratio", params | {"period": "1d"})
              if int(x.get("timestamp", 0)) <= day_ms]
    ratio = float(max(ratios, key=lambda x: int(x["timestamp"]))["buyRatio"]) if ratios else None
    candle = next((x for x in _public_once("/v5/market/premium-index-price-kline", params | {"interval": "D"})
                   if int(x[0]) == day_ms), None)
    return ratio, 100 * float(candle[4]) if candle else None


def market_quote(symbol: str) -> Quote | None:
    """Лучшие цены стакана, индекс и фандинг Bybit сейчас — телеметрия входов/выходов модели (спред, премия токена;
    29.10.2026). Не влияет на модель: сбой запроса — None."""
    try:
        import requests
        from market.market import BYBIT_PUBLIC, _throttle
        _throttle()
        data = requests.get(f"{BYBIT_PUBLIC}/v5/market/tickers",
                            params={"category": "linear", "symbol": f"{symbol}USDT"}, timeout=10).json()
        t = data["result"]["list"][0]
    except Exception:
        return None
    return Quote(int(time.time() * 1000), _num(t.get("bid1Price")), _num(t.get("ask1Price")),
                 _num(t.get("indexPrice")), _num(t.get("fundingRate")))
