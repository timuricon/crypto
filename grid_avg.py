"""
REAL-бот усреднения (вид «AVG» в grid_real; раунды 372 / 379 / 380, реестр 24.12; владелец 24.12: «стоп нужен,
останавливается после стопа — нужен разбор»). DRY-модели нет: сигнал считает этот модуль.

Монеты («спокойный пул»): топ-20 по обороту (медиана 30 дней ≥ $5 млн в день), старше года, первый ордер не меньше
  $6 и лота; из них без трети с самым большим размахом 4-часовых свечей за 14 дней; список — раз в pool_days дней.
Вход: RSI(14) 4 ч закрылся ≥ 30 после закрытия < 30 — по рынку в начале следующей свечи (не позже 30 минут).
Общий обвал: новых сделок нет, пока BTC ниже своего максимума за 365 дней больше чем на 30% (раунд 407); открытые доживают.
Сделка: $200 на бота, ×3 = $600 в 9 ордерах (первый $12.2, каждый следующий × 1.4), докупки на −1.1 … −38.4% от входа —
  все лимитки стоят на бирже сразу; тейк +3% от средней биржи, с 10-го дня +0.3%.
Стоп: на бирже с первого ордера, на цене, где потеряно $200 с комиссиями (≈ −50% от входа, ниже последней докупки).
После тейка бот свободен. После любого другого конца монета и место бота стоят, пока владелец не снимет паузу:
  /breakout real avgok СИМВОЛ. Закрытие всего счёта («закрыть все», автостоп) паузы не ставит.
Риск не входит в общий лимит 8% (один бот — ~7% капитала, лимит закрылся бы для всех модулей); своя граница: депозиты
  живых ботов и ботов на паузе ≤ nav_cap капитала и ≤ max_sessions ботов. Номинал ботов входит в потолок счёта 1.5×.
Чистые функции и файл состояния avg_grid.json — здесь; ордера, исполнения и сессии — общие с K+ в grid_real.
"""
from __future__ import annotations

import json
import statistics
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from breakout.config import AVG_GRIDS, AvgGridConfig, GridRealConfig, state_path
from breakout.exchange import Instrument, LivePosition, round_to_step

if TYPE_CHECKING:
    from breakout.grid_real import GridBook, ModelStart, OrderSpec, RealGrid
    from breakout.real import RealReport
    from breakout.universe import Klines

STATE_FILE = "avg_grid.json"
H4, DAY = 4 * 3_600_000, 86_400_000
FEE = 0.001                           # на сторону: лимитки 0.036%, рыночные до 0.155% с проскальзыванием
FILLED = 0.999
SETTLE_MS = 60_000                    # биржа дописывает закрытую свечу
FAILS_MAX = 5                         # столько монет из кандидатов могут не ответить; больше — список не меняется
NO_PAUSE = "автостоп счёта"
TAKE = "тейк"
NO_ENTRY = "вход не исполнился на бирже"


# ───────────────────────── сделка ─────────────────────────

def model_cfg(model: str) -> AvgGridConfig:
    if model not in AVG_GRIDS:
        raise ValueError(f"grid_avg: {model} нет в AVG_GRIDS")
    return AVG_GRIDS[model]


def parts_usd(a: AvgGridConfig) -> list[float]:
    raw = [a.mult ** i for i in range(a.orders + 1)]
    return [a.deposit * a.leverage * x / sum(raw) for x in raw]


def drops(a: AvgGridConfig) -> list[float]:
    """Глубина ордеров от цены входа, доля (0 — вход)."""
    out = [0.0]
    for i in range(a.orders):
        out.append(out[-1] + a.step * a.widen ** i)
    return out


def qty_of(inst: Instrument, price: float, usd: float, min_order: float) -> float:
    """Монет на $ у цены уровня: ближайший лот, но не меньше минимума биржи и min_order."""
    if price <= 0 or usd <= 0:
        raise ValueError(f"grid_avg: цена {price} / сумма {usd} должны быть > 0")
    near = round_to_step(usd / price + inst.qty_step / 2, inst.qty_step, up=False)
    least = round_to_step(max(min_order, inst.min_notional) / price, inst.qty_step, up=True)
    return max(near, least, inst.min_qty)


def plan(a: AvgGridConfig, inst: Instrument, base: float) -> list[tuple[float, float]]:
    """(цена, монет) всех ордеров сделки от цены входа; [0] — вход."""
    return [(base * (1 - d), qty_of(inst, base * (1 - d), usd, a.min_order)) for d, usd in zip(drops(a), parts_usd(a))]


def stop_frac(a: AvgGridConfig, orders: list[tuple[float, float]]) -> float:
    """Стоп — доля от цены входа: все ордера исполнены, потеря с комиссиями = депозит."""
    paid, coins = sum(x * q for x, q in orders), sum(q for _, q in orders)
    stop = (paid * (1 + FEE) - a.deposit) / (coins * (1 - FEE))
    return 1 - stop / orders[0][0]


def size(cfg: GridRealConfig, st: "ModelStart", inst: Instrument, price: float, equity: float, book: "GridBook",
         now: int) -> "RealGrid | str":
    from breakout.grid_real import RealGrid, live
    a = model_cfg(cfg.model)
    used = a.deposit * (sum(s.kind == cfg.kind for s in live(book)) + len(load_state().paused))
    if used + a.deposit > cfg.nav_cap * equity:
        return (f"депозиты ботов ${used:.0f} + ${a.deposit:.0f} > {100 * cfg.nav_cap:.0f}% капитала ${equity:.2f}")
    orders = plan(a, inst, price)
    total = sum(x * q for x, q in orders)
    if total > 1.1 * a.deposit * a.leverage:
        return f"лот крупный: сделка ${total:.0f} вместо ${a.deposit * a.leverage:.0f}"
    sf = stop_frac(a, orders)
    if not drops(a)[-1] < sf < 1:
        return f"стоп −{100 * sf:.1f}% выше последней докупки −{100 * drops(a)[-1]:.1f}%"
    s = RealGrid(book.next_id, cfg.kind, cfg.model, st.ref, st.symbol, "LONG", now, 0, price, price * (1 - sf), 0.0, 0.0,
                 orders[0][0] * orders[0][1], a.deposit, notional=total,
                 note=f"депозит ${a.deposit:.0f} ×{a.leverage}, вход ${orders[0][0] * orders[0][1]:.2f}, докупок "
                      f"{a.orders} до −{100 * drops(a)[-1]:.0f}%, стоп −{100 * sf:.0f}%, тейк +{100 * a.take:g}%")
    s.stop_frac, s.parts = sf, parts_usd(a)
    return s


def take_frac(s: "RealGrid", now: int) -> float:
    a = model_cfg(s.model)
    return a.easy_take if now - s.start_ts >= a.easy_days * DAY else a.take


def filled_of(s: "RealGrid", tag: str) -> float:
    return sum(o.filled for o in s.orders.values() if o.tag == tag)


def want(s: "RealGrid", here: LivePosition | None, inst: Instrument, now: int) -> dict[str, "OrderSpec"]:
    """Нужные лимитки: тейк на всю позицию (первым — он важнее) и все недобранные докупки сверху вниз."""
    from breakout.grid_real import OrderSpec
    if here is None or s.first <= 0:
        return {}
    tp = f"d{s.deal}tp"
    out = {tp: OrderSpec(tp, "Sell", here.avg_price * (1 + take_frac(s, now)), here.size, True)}
    if s.frozen:
        return out
    orders = plan(model_cfg(s.model), inst, s.first)
    total = orders[0][1]
    for i, (price, target) in enumerate(orders[1:], start=1):
        tag = f"d{s.deal}s{i}"
        total += target
        left = min(target - filled_of(s, tag), total - here.size)          # выше плана позицию не выводим
        qty = round_to_step(left + inst.qty_step / 2, inst.qty_step, up=False)
        if left > (1 - FILLED) * target and qty >= inst.min_qty and qty * price >= inst.min_notional:
            out[tag] = OrderSpec(tag, "Buy", price, qty, False)
    return out


def overfilled(s: "RealGrid", here: LivePosition, inst: Instrument) -> str | None:
    """Позиция больше всей сделки или докупка исполнена сверх объёма → причина."""
    orders = plan(model_cfg(s.model), inst, s.first)
    for i, (_, target) in enumerate(orders[1:], start=1):
        got = filled_of(s, f"d{s.deal}s{i}")
        if got > 1.05 * target + inst.qty_step:
            return f"докупка {i} исполнена {got:g} при объёме {target:g}"
    most = sum(q for _, q in orders)
    return f"позиция {here.size:g} больше всей сделки {most:g}" if here.size > 1.02 * most + inst.qty_step else None


def exit_reason(s: "RealGrid", price: float, stopped: bool) -> str | None:
    return "STOP" if stopped or (s.first > 0 and price <= s.stop_px) else None


def flat_reason(s: "RealGrid", stopped: bool) -> str | None:
    """Позиции нет после входа → чем кончилась сделка; None — биржа ещё не прислала исполнение, ждать сверку."""
    if stopped:
        return "STOP"
    if filled_of(s, f"d{s.deal}tp") > 0:
        return TAKE
    s.size_bad += 1
    if s.size_bad < 3:
        return None
    return NO_ENTRY if s.first <= 0 else "позиция закрыта не ботом (вручную / биржей)"


def where(s: "RealGrid", now: int) -> str:
    days = (now - s.start_ts) / DAY
    done = sum(filled_of(s, f"d{s.deal}s{i}") > 0 for i in range(1, model_cfg(s.model).orders + 1))
    return (f"день {days:.1f}, докупок {done}/{model_cfg(s.model).orders}, тейк +{100 * take_frac(s, now):g}%, стоп "
            f"{s.stop_px:.6g}" + (", докупки сняты" if s.frozen else ""))


# ───────────────────────── состояние: пул, сигналы, паузы ─────────────────────────

@dataclass
class AvgState:
    pool_ts: int = 0
    pool: list[str] = field(default_factory=list)
    bar: int = 0                                              # открытие свечи, на которой посчитаны сигналы
    signals: list[str] = field(default_factory=list)
    paused: dict[str, str] = field(default_factory=dict)      # монета → чем кончилась сделка
    levels: dict[str, float] = field(default_factory=dict)    # монета пула → RSI 4 ч закрытой свечи; только для статуса
    last: list = field(default_factory=list)                  # последний сигнал пула: [монета, открытие свечи входа, мс]
    recent: int = 0                                           # сигналов пула за 30 дней
    btc_gap: float | None = None                              # закрытие BTC от уровня, выше которого входы разрешены, доля
    btc_top: float | None = None                              # максимум BTC за 365 дней; None — ещё не считали


def load_state() -> AvgState:
    file = Path(state_path(STATE_FILE))
    if not file.exists():
        return AvgState()
    try:
        return AvgState(**json.loads(file.read_text(encoding="utf-8")))
    except (ValueError, TypeError) as e:
        raise RuntimeError(f"{file.name} повреждён ({e}) — бот усреднения не стартует, нужен разбор") from e


def save_state(st: AvgState) -> None:
    file = Path(state_path(STATE_FILE))
    tmp = file.with_suffix(".tmp")
    tmp.write_text(json.dumps(asdict(st), ensure_ascii=False), encoding="utf-8")
    tmp.replace(file)


def after_end(s: "RealGrid", reason: str, report: "RealReport") -> None:
    """Конец сделки не по тейку — монета и место бота на паузе до разбора."""
    st = load_state()
    if reason == NO_ENTRY:
        report.alerts.append(f"⚠️ бот усреднения {s.symbol}: {reason} — денег не потрачено, ждёт следующего сигнала")
    if reason in (TAKE, NO_PAUSE, NO_ENTRY) or s.symbol in st.paused:
        return
    st.paused[s.symbol] = reason
    save_state(st)
    report.alerts.append(f"🛑 бот усреднения {s.symbol}: {reason}. Монета и место бота стоят до разбора; снять паузу — "
                         f"/breakout real avgok {s.symbol} confirm")


def resume(symbol: str) -> str:
    st = load_state()
    if symbol not in st.paused:
        raise ValueError(f"{symbol} не на паузе. На паузе: {', '.join(st.paused) or 'никого'}")
    why = st.paused.pop(symbol)
    save_state(st)
    return f"Пауза {symbol} снята ({why}). Новая сделка — по следующему сигналу."


def start_blocker(cfg: GridRealConfig, symbol: str, busy: int) -> str | None:
    paused = load_state().paused
    if symbol in paused:
        return f"монета на паузе ({paused[symbol]}) — /breakout real avgok {symbol} confirm"
    if busy + len(paused) >= cfg.max_sessions:
        return f"занято ботов {busy}, на паузе {len(paused)}, всего мест {cfg.max_sessions}"
    return None


def state_lines() -> list[str]:
    st = load_state()
    out = [f"    пул ({len(st.pool)}): {', '.join(st.pool)}"] if st.pool else []
    return out + [f"    {market_line(st)}"] + waiting_lines(st) + [f"    🛑 {s} на паузе: {why} — /breakout real avgok {s} confirm" for s, why in st.paused.items()]


def bearish(st: AvgState) -> bool:
    """Новые сделки запрещены: BTC далеко от максимума года или его свечей ещё нет."""
    return any(a.btc_fall for a in AVG_GRIDS.values()) and (st.btc_top is None or st.btc_gap is None or st.btc_gap <= 0)


def market_line(st: AvgState) -> str:
    fall = max(a.btc_fall for a in AVG_GRIDS.values())
    if not fall:
        return "правило BTC / максимум года выключено"
    if st.btc_top is None or st.btc_gap is None:
        return "BTC и максимум года — после следующей 4-часовой свечи, до неё новых сделок нет"
    level = st.btc_top * (1 - fall)
    down = 100 * (1 - (1 - fall) * (1 + st.btc_gap))
    return f"BTC на {down:.0f}% ниже максимума года ({st.btc_top:,.0f}), входы — выше {level:,.0f}: " + ("новых сделок нет" if bearish(st) else "входы разрешены")


def waiting_lines(st: AvgState) -> list[str]:
    """Сколько молчит RSI и кто ближе к сигналу; цифры — на закрытие последней 4-часовой свечи."""
    if not st.levels:
        return ["    RSI монет появится после следующей 4-часовой свечи"]
    stamp = lambda ts: time.strftime("%d.%m %H:%M", time.gmtime(ts / 1000))  # noqa: E731
    text = (f"последний сигнал {st.last[0]} {stamp(st.last[1])} UTC, {(st.bar - st.last[1]) / DAY:.1f} дн. назад"
            if st.last else "сигналов давно не было")
    order = sorted(st.levels.items(), key=lambda z: z[1])
    level = min(a.rsi_level for a in AVG_GRIDS.values())
    under, above = [z for z in order if z[1] < level], [z for z in order if z[1] >= level]
    show = lambda v: ", ".join(f"{s} {x:.0f}" for s, x in v)                 # noqa: E731
    return [f"    {text}; за 30 дней сигналов {st.recent}",
            *([f"    RSI ниже {level:g}, вход при возврате выше: {show(under)}"] if under else []),
            f"    ближе к {level:g} (RSI 4 ч на {stamp(st.bar)} UTC): {show(above[:4])}"]


# ───────────────────────── сигнал и пул ─────────────────────────

@dataclass(frozen=True)
class Feed:
    """Откуда модуль берёт данные (в тестах — подделка)."""
    turnover24h: Callable[[], dict[str, float]]
    klines: Callable[[str, str, int], "Klines"]              # монета, интервал, длина бара мс → закрытые бары
    instrument: Callable[[str], Instrument]
    not_crypto: Callable[[], set[str]]


def live_feed(client: object) -> Feed:
    from breakout.universe import bybit_klines, bybit_turnover24h
    return Feed(bybit_turnover24h, bybit_klines, client.instrument, not_crypto)


def not_crypto() -> set[str]:
    """Кого модули монет не берут: акции (список старого бота и то, что биржа сама назвала не монетами), стейблы, обёртки, фонды."""
    from core.config import get_tokenized_stocks
    from breakout.config import CRYPTO_IN_STOCK_LIST, STOCK_EXCLUDED
    from breakout.universe import STABLE_OR_WRAPPED, not_coins
    known = set(get_tokenized_stocks()) | STOCK_EXCLUDED | STABLE_OR_WRAPPED | {"QQQ", "SPY"}
    return (known - CRYPTO_IN_STOCK_LIST) | not_coins()


def rsi(closes: list[float], n: int = 14) -> list[float]:
    """RSI со сглаживанием Уайлдера — как r363.rsi."""
    up = down = 0.0
    out = []
    for i, c in enumerate(closes):
        d = c - closes[i - 1] if i else 0.0
        up += (max(d, 0.0) - up) / n
        down += (max(-d, 0.0) - down) / n
        out.append(100 - 100 / (1 + up / max(down, 1e-12)))
    return out


def left_oversold(closes: list[float], level: float) -> bool:
    r = rsi(closes)
    return len(r) >= 180 and r[-2] < level <= r[-1]


def turn_of(k: "Klines") -> float:
    """Оборот в день: 6 × медиана 180 последних закрытых 4-часовых свечей (30 дней)."""
    return 6 * statistics.median(k.turnover[-180:]) if len(k.turnover) >= 180 else 0.0


def build_pool(a: AvgGridConfig, feed: Feed) -> list[str]:
    skip, day = feed.not_crypto(), feed.turnover24h()
    names = sorted((s for s in day if s not in skip), key=lambda s: -day[s])[:a.candidates]
    rows, failed = [], []
    for s in names:
        try:
            row = pool_row(a, feed, s)
        except (RuntimeError, ValueError) as e:
            failed.append(f"{s}: {str(e)[:60]}")
            continue
        if row:
            rows.append(row)
    if len(failed) > FAILS_MAX:
        raise RuntimeError(f"пул не собран, не ответили {len(failed)}: {'; '.join(failed[:3])}")
    top = sorted(rows)[:a.top]
    if len(top) < 6:
        raise RuntimeError(f"пул не собран: подходят только {len(top)} монет")
    return [s for _, s, _ in sorted(top, key=lambda z: z[2])[:len(top) * 2 // 3]]


def pool_row(a: AvgGridConfig, feed: Feed, s: str) -> tuple[float, str, float] | None:
    """(−оборот, монета, размах) или None, если монета не подходит."""
    k = feed.klines(s, "240", H4)
    turn = turn_of(k)
    if turn < a.min_turn:
        return None
    if len(feed.klines(s, "D", DAY).closed) < a.min_age_days:
        return None
    if parts_usd(a)[0] < max(a.min_order, feed.instrument(s).min_qty * k.closed[-1].c):
        return None
    return -turn, s, statistics.fmean(b.h / b.l - 1 for b in k.closed[-84:])


def model_starts(cfg: GridRealConfig, now: int, feed: Feed, report: "RealReport") -> list["ModelStart"]:
    """Сигналы свечи, закрывшейся только что; считаются один раз за свечу, первыми — самые оборотистые."""
    from breakout.grid_real import ModelStart
    a, bar = model_cfg(cfg.model), now // H4 * H4
    if not SETTLE_MS <= now - bar <= cfg.start_late_ms:
        return []
    st = load_state()
    if st.bar != bar:
        if not st.pool or bar - st.pool_ts // H4 * H4 >= a.pool_days * DAY:
            old, st.pool, st.pool_ts = st.pool, build_pool(a, feed), bar
            if set(old) != set(st.pool):
                report.lines.append(f"📋 бот усреднения: пул изменился — {', '.join(st.pool)}")
        st.btc_top, st.btc_gap = btc_year(a, bar, feed)
        look(a, st, bar, feed)
        if st.signals and bearish(st):
            report.lines.append(f"⏸ бот усреднения: сигнал {', '.join(st.signals)} пропущен — {market_line(st)}")
        save_state(st)
    return [] if bearish(st) else [ModelStart(f"V{s}{bar}", s, bar, 0) for s in st.signals]


def btc_year(a: AvgGridConfig, bar: int, feed: Feed) -> tuple[float | None, float | None]:
    """Максимум закрытий BTC за 365 дней до bar и закрытие последней свечи относительно уровня «максимум − btc_fall», доля."""
    if not a.btc_fall:
        return None, None
    since = bar - 365 * DAY
    days = [b.c for b in feed.klines("BTC", "D", DAY).closed if b.t + DAY > since]
    bars = [b for b in feed.klines("BTC", "240", H4).closed if b.t + H4 > since]
    if len(days) < 360 or not bars or bars[-1].t != bar - H4:
        raise RuntimeError("нет свежих свечей BTC для правила «максимум года» — новых сделок нет")
    top = max(*days, *(b.c for b in bars))
    return top, bars[-1].c / (top * (1 - a.btc_fall)) - 1


def past_signals(k: "Klines", level: float) -> list[int]:
    """Открытия свечей, где был бы вход, по всей загруженной истории."""
    r = rsi([b.c for b in k.closed])
    return [k.closed[i].t + H4 for i in range(179, len(r)) if r[i - 1] < level <= r[i]]


def look(a: AvgGridConfig, st: AvgState, bar: int, feed: Feed) -> None:
    """Сигналы свечи bar — для входов; RSI монет и прошлые сигналы — для статуса."""
    found, past, st.levels = [], [], {}
    for s in st.pool:
        k = feed.klines(s, "240", H4)
        if not k.closed or k.closed[-1].t != bar - H4:
            continue
        closes = [b.c for b in k.closed]
        if left_oversold(closes, a.rsi_level):
            found.append((-turn_of(k), s))
        st.levels[s] = round(rsi(closes)[-1], 1)
        past += [(t, s) for t in past_signals(k, a.rsi_level)]
    st.signals, st.bar = [s for _, s in sorted(found)], bar
    st.last = [max(past)[1], max(past)[0]] if past else []
    st.recent = sum(t > bar - 30 * DAY for t, _ in past)
