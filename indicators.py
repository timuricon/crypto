"""Индикаторы и режим рынка — чистые функции над списками баров."""
from __future__ import annotations

import statistics

from dataclasses import dataclass
from datetime import date, datetime, timedelta


@dataclass(frozen=True)
class Bar:
    t: int          # начало бара, unix ms UTC
    day: str        # YYYY-MM-DD (UTC)
    o: float
    h: float
    l: float
    c: float


def ema(values: list[float], period: int) -> list[float | None]:
    """EMA с SMA-стартом; None до накопления period значений."""
    out: list[float | None] = [None] * len(values)
    if len(values) < period:
        return out
    k = 2 / (period + 1)
    cur = sum(values[:period]) / period
    out[period - 1] = cur
    for i in range(period, len(values)):
        cur = values[i] * k + cur * (1 - k)
        out[i] = cur
    return out


def atr(bars: list[Bar], period: int) -> list[float | None]:
    """ATR по Уайлдеру."""
    out: list[float | None] = [None] * len(bars)
    if len(bars) < period:
        return out
    tr = [bars[0].h - bars[0].l] + [
        max(b.h - b.l, abs(b.h - p.c), abs(b.l - p.c)) for p, b in zip(bars, bars[1:])
    ]
    cur = sum(tr[:period]) / period
    out[period - 1] = cur
    for i in range(period, len(bars)):
        cur = (cur * (period - 1) + tr[i]) / period
        out[i] = cur
    return out


def market_regimes(bars: list[Bar], fast: int, slow: int) -> dict[str, str]:
    """День → BULL (EMA50>EMA200 и close>EMA50) / NEUTRAL / BEAR (EMA50<EMA200)."""
    closes = [b.c for b in bars]
    e_fast, e_slow = ema(closes, fast), ema(closes, slow)
    out: dict[str, str] = {}
    for b, f, s in zip(bars, e_fast, e_slow):
        if f is None or s is None:
            continue
        if f > s:
            out[b.day] = "BULL" if b.c > f else "NEUTRAL"
        else:
            out[b.day] = "BEAR"
    return out


# ───────────── состояния и метки раундов 36–40 (формулы scripts/regime_study, regime_check, regime_split) ─────────────

STATE_BULL, STATE_PULLBACK, STATE_REBOUND, STATE_BEAR = "BULL", "ОТКАТ", "ОТСКОК", "BEAR"
STATE_PULLBACK_SHALLOW, STATE_PULLBACK_DEEP = "ОТКАТ мелкий", "ОТКАТ глубокий"
NORMAL_ATR_DAYS, NORMAL_ATR_MIN = 180, 60


def atr_sma(bars: list[Bar], period: int = 14) -> list[float | None]:
    """ATR исследований раундов 36–40 (regime_study.atr): простое среднее TR за period баров (не Уайлдер)."""
    out: list[float | None] = [None] * len(bars)
    tr = [bars[0].h - bars[0].l] + [max(b.h - b.l, abs(b.h - p.c), abs(b.l - p.c)) for p, b in zip(bars, bars[1:])]
    for i in range(period - 1, len(bars)):
        out[i] = sum(tr[i - period + 1:i + 1]) / period
    return out


def state4(close: float, e50: float | None, e200: float | None) -> str | None:
    """Состояние по EMA50/200 (39б): BULL, ОТКАТ (нынешний NEUTRAL), ОТСКОК (EMA50 ≤ EMA200, close > EMA50), BEAR."""
    if e50 is None or e200 is None:
        return None
    if e50 > e200:
        return STATE_BULL if close > e50 else STATE_PULLBACK
    return STATE_REBOUND if close > e50 else STATE_BEAR


def btc_state(close: float, e50: float | None, e200: float | None) -> str | None:
    """Состояние BTC для разборов NEUTRAL (regime_split.btc_states): ОТКАТ делится на мелкий (close ≥ EMA200) и глубокий."""
    s = state4(close, e50, e200)
    if s != STATE_PULLBACK:
        return s
    return STATE_PULLBACK_SHALLOW if close >= e200 else STATE_PULLBACK_DEEP


def market_states4(bars: list[Bar], fast: int, slow: int) -> dict[str, str]:
    """День → state4 по закрытию дня (BEAR здесь строже, чем в market_regimes: ещё и close ≤ EMA50)."""
    closes = [b.c for b in bars]
    e_fast, e_slow = ema(closes, fast), ema(closes, slow)
    return {b.day: s for b, f, w in zip(bars, e_fast, e_slow) if (s := state4(b.c, f, w)) is not None}


def market_btc_states(bars: list[Bar], fast: int, slow: int) -> dict[str, str]:
    """День → состояние BTC с делением ОТКАТА на мелкий / глубокий (btc_state, regime_split.btc_states)."""
    closes = [b.c for b in bars]
    e_fast, e_slow = ema(closes, fast), ema(closes, slow)
    return {b.day: s for b, f, w in zip(bars, e_fast, e_slow) if (s := btc_state(b.c, f, w)) is not None}


def market_deep(bars: list[Bar], slow: int, days: int = 365, fall: float = 0.30) -> dict[str, str]:
    """День → «ГЛУБОКО ВНИЗУ»: BTC ниже EMA slow и дальше fall от максимума закрытий days дней (раунд 423); иначе «не глубоко»."""
    closes = [b.c for b in bars]
    out = {}
    for i, (b, e) in enumerate(zip(bars, ema(closes, slow))):
        if e is not None:
            low = b.c <= e and b.c < (1 - fall) * max(closes[max(0, i - days + 1):i + 1])
            out[b.day] = "ГЛУБОКО ВНИЗУ" if low else "не глубоко"
    return out


def market_tide(coins: list[tuple[list[Bar], list[float]]], top: int = 100, slow: int = 50, days: int = 30, known: int = 15) -> dict[str, str]:
    """День → «ПРИЛИВ» / «ОТЛИВ» по закрытию этого дня (раунды 425, 433). coins — дневки монеты и оборот. Среди top монет по медиане
    оборота days последних дней считается доля close выше EMA slow: ПРИЛИВ с 50% и до падения ниже 40%. Меньше known монет — дня нет."""
    seen: dict[str, list[tuple[float, bool | None]]] = {}
    for bars, turn in coins:
        line = ema([b.c for b in bars], slow)
        for k in range(days - 1, len(bars)):
            above = bars[k].c > line[k] if line[k] is not None else None
            seen.setdefault(bars[k].day, []).append((statistics.median(turn[k - days + 1:k + 1]), above))
    out, wet = {}, False
    for day in sorted(seen):
        first = [up for _, up in sorted(seen[day], key=lambda x: -x[0])[:top] if up is not None]
        if len(first) < known:
            continue
        share = sum(first) / len(first)
        wet = share >= 0.5 or wet and share >= 0.4
        out[day] = "ПРИЛИВ" if wet else "ОТЛИВ"
    return out


def market_month(bars: list[Bar], days: int = 30, limit: float = 0.15) -> dict[str, str]:
    """День → «BTC ЛЕТИТ»: к закрытию этого дня BTC вырос за days дней больше чем на limit (раунд 446); иначе «BTC НЕ ЛЕТИТ»."""
    return {b.day: "BTC ЛЕТИТ" if b.c / old.c - 1 > limit else "BTC НЕ ЛЕТИТ" for old, b in zip(bars, bars[days:])}


def pct_rank_at(values: list[float | None], i: int, n: int = 180, min_obs: int = 60) -> float | None:
    """Доля значений за n баров по i включительно, не превышающих values[i] (regime_study.pct_rank)."""
    window = [v for v in values[max(0, i - n + 1):i + 1] if v is not None]
    if values[i] is None or len(window) < min_obs:
        return None
    return sum(v <= values[i] for v in window) / len(window)


def normal_atr_at(atr_pct: list[float | None], i: int) -> float | None:
    """«Обычный» ATR% (regime_check.normal_atr): медиана за 180 дней по i включительно; при истории 60–179 — за всю."""
    if i < NORMAL_ATR_MIN - 1:
        return None
    window = [v for v in atr_pct[max(0, i - NORMAL_ATR_DAYS + 1):i + 1] if v is not None]
    if not window or (i < NORMAL_ATR_DAYS - 1 and len(window) < NORMAL_ATR_MIN):
        return None
    window.sort()
    mid = len(window) // 2
    return window[mid] if len(window) % 2 else (window[mid - 1] + window[mid]) / 2


def drop30_in_normal_atr(bars: list[Bar], atr_pct: list[float | None], i: int) -> float | None:
    """Отход close от максимума закрытий 30 дней в «обычных» ATR (regime_split dd30n); ≤ −2 — «настоящий» откат."""
    norm = normal_atr_at(atr_pct, i)
    if i < 29 or not norm:
        return None
    high30 = max(b.c for b in bars[i - 29:i + 1])
    return (bars[i].c / high30 - 1) / norm


def _last_before(bars: list[Bar], day: str) -> int | None:
    """Индекс последнего бара с днём раньше day (дневки)."""
    for k in range(len(bars) - 1, -1, -1):
        if bars[k].day < day:
            return k
    return None


def coin_labels(bars: list[Bar], entry_day: str, squeeze_atr: float, squeeze_rank: float,
                lookback: int) -> tuple[str | None, int | None]:
    """По дневкам монеты: (состояние state4 накануне дня входа, было ли сжатие в lookback дней до входа — 1/0)."""
    p = _last_before(bars, entry_day)
    if p is None:
        return None, None
    closes = [b.c for b in bars[:p + 1]]
    e50, e200 = ema(closes, 50), ema(closes, 200)
    a = atr_sma(bars[:p + 1], 14)
    atr_pct = [x / b.c if x is not None else None for x, b in zip(a, bars[:p + 1])]
    days = set()
    d = datetime.fromisoformat(entry_day)
    for k in range(1, lookback + 1):
        days.add((d - timedelta(days=k)).date().isoformat())
    squeeze = 0
    for k in range(max(0, p - lookback - 5), p + 1):
        if bars[k].day not in days or atr_pct[k] is None:
            continue
        rank = pct_rank_at(atr_pct, k)
        if atr_pct[k] <= squeeze_atr and rank is not None and rank <= squeeze_rank:
            squeeze = 1
    return state4(bars[p].c, e50[p], e200[p]), squeeze


def rise_from_low(bars: list[Bar], entry_day: str, days: int = 90) -> float | None:
    """Рост close накануне дня входа от минимума low за days дней по тот день включительно (regime_study rise90)."""
    p = _last_before(bars, entry_day)
    if p is None or p < days - 1:
        return None
    low = min(b.l for b in bars[p - days + 1:p + 1])
    return bars[p].c / low - 1 if low > 0 else None


def from_max_close(bars: list[Bar], entry_day: str, days: int = 365) -> float | None:
    """Отход close накануне дня входа от максимума закрытий за days дней по тот день включительно (P48, раунд 48)."""
    p = _last_before(bars, entry_day)
    if p is None or p < days - 1:
        return None
    return bars[p].c / max(b.c for b in bars[p - days + 1:p + 1]) - 1


def from_ema200_atr(bars: list[Bar], entry_day: str) -> float | None:
    """Close накануне дня входа от EMA200 в ATR14 (простое среднее) — признак «до EMA200» раундов 341 / 343."""
    p = _last_before(bars, entry_day)
    if p is None:
        return None
    e, a = ema([b.c for b in bars[:p + 1]], 200)[p], atr_sma(bars[:p + 1], 14)[p]
    return (bars[p].c - e) / a if e is not None and a else None


def days_after_bull(bars: list[Bar], entry_day: str) -> int | None:
    """Дней от последнего дня BULL до дня накануне входа (411): 0 — BULL накануне; BULL в свечах не было — от первого
    дня, где состояние известно; None — мало истории."""
    p = _last_before(bars, entry_day)
    states = market_states4(bars[:p + 1], 50, 200) if p is not None else {}
    if not states:
        return None
    last = max((day for day, s in states.items() if s == STATE_BULL), default=min(states))
    return (date.fromisoformat(bars[p].day) - date.fromisoformat(last)).days


def turnover_ratio(bars: list[Bar], turnover: list[float], entry_day: str, short: int = 7,
                   long: int = 30) -> float | None:
    """Средний оборот short дней к long дням по день накануне входа (раунд 114: < 0.75 — лонгам хуже, 115 F4)."""
    p = _last_before(bars, entry_day)
    if p is None or p < long - 1 or len(turnover) != len(bars):
        return None
    base = sum(turnover[p - long + 1:p + 1]) / long
    return sum(turnover[p - short + 1:p + 1]) / short / base if base > 0 else None


def breadth_above(series: list[tuple[list[Bar], list[float | None]]], entry_day: str,
                  min_coins: int = 20) -> float | None:
    """Доля монет (%) с close выше своей EMA на день накануне входа (раунд 114: < 9.09% — лонгам хуже, 115 F1).
    series — (дневки, EMA) монет вселенной; монета без бара ровно в тот день или без EMA не считается."""
    prev = (datetime.fromisoformat(entry_day) - timedelta(days=1)).date().isoformat()
    above = total = 0
    for bars, line in series:
        p = _last_before(bars, entry_day)
        if p is None or bars[p].day != prev or line[p] is None:
            continue
        total += 1
        above += bars[p].c > line[p]
    return 100 * above / total if total >= min_coins else None


def btc_labels(bars: list[Bar], entry_day: str) -> tuple[str | None, float | None]:
    """По дневкам BTC: (состояние BTC накануне дня входа — с делением ОТКАТА, отход от максимума 30 дней в обычных ATR)."""
    p = _last_before(bars, entry_day)
    if p is None:
        return None, None
    closes = [b.c for b in bars[:p + 1]]
    e50, e200 = ema(closes, 50), ema(closes, 200)
    a = atr_sma(bars[:p + 1], 14)
    atr_pct = [x / b.c if x is not None else None for x, b in zip(a, bars[:p + 1])]
    return btc_state(bars[p].c, e50[p], e200[p]), drop30_in_normal_atr(bars[:p + 1], atr_pct, p)


# ───────────────────────── размер по глубине падения (раунд 180) ─────────────────────────

def move_7d(closed: list[Bar], day: str) -> float | None:
    """Ход цены за 7 дней к закрытию дня day: close[day] / close[day − 7] − 1; нет дня или истории — None."""
    i = next((k for k in range(len(closed) - 1, -1, -1) if closed[k].day == day), None)
    if i is None or i < 7 or closed[i - 7].c <= 0:
        return None
    return closed[i].c / closed[i - 7].c - 1


def depth_mult(move: float | None, cuts: tuple[float, float], mults: tuple[float, float, float]) -> float:
    """Множитель размера: падение глубже cuts[0] — mults[0], до cuts[1] — mults[1], мельче — mults[2]; нет данных — 1."""
    if move is None:
        return 1.0
    return mults[0] if move <= cuts[0] else mults[1] if move <= cuts[1] else mults[2]

