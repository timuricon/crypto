"""
REAL-боты «нон-стоп» (вид «NS» в grid_real): шорт в отлив (раунды 425 / 431 / 442) и лонг в прилив (443 / 444), реестр 25.12.
DRY-модели нет: рынок, монеты и вход считает этот модуль; ордера, исполнения и сессии — общие с K+ и ботом усреднения в grid_real.

Рынок решается на открытии дня запуска (00:00 UTC). Прилив — выше EMA50 дня хотя бы половина монет топ-100 по обороту, и пока их не
  меньше 40%; иначе отлив.
ШОРТ — отлив, понедельник, 4 места. Монеты «памп выдохся»: сильно выросли за 60 дней, но за 7 дней уже не растут, оборот за сутки и за
  неделю ниже среднего за месяц, фандинг за 14 дней не задран. Круг: ниже EMA50 дня, оборот от $0.3 млн. Вход — RSI(14) 4 ч закрылся
  выше 55; тейк −6% от средней биржи, с 5-го дня сделки −0.3%; стоп на бирже — сделка теряет 40% депозита (≈ +36% от входа).
ЛОНГ — прилив и BTC за 30 дней вырос больше чем на 15%; место в понедельник и место в четверг. Монеты — лидеры: рост за 14, 30 и 60
  дней, расстояние от EMA50 дня, размах. Круг: выше EMA50 дня, оборот от $5 млн. Вход сразу; тейк +3%; потеряно 25% депозита на конец
  суток — неделя монеты кончена (не стоп, разбора не ждёт); стоп на бирже — сделка теряет весь депозит (≈ −50% от входа).
Общее: место (сессия) — одна монета на 7 дней; порядок монет — место в круге по пяти признакам поровну; докупки лимитками, те, что
  дальше стопа, не ставятся; после тейка — новая сделка со следующего часа; в конце срока позиция закрывается по рынку.
После стопа монета и место стоят до разбора (владелец 24.12): /breakout real avgok МОНЕТА.
Тормоз: закрытые недели упали от своего максимума на brake $ — новых недель нет до /breakout real avgok НОНСТОП (НОНСТОПЛОНГ).
Риск не входит в общий лимит 8%: своя граница — стопы всех мест ≤ nav_cap капитала. Номинал мест входит в потолок счёта 1.5×.
"""
from __future__ import annotations

import json
import math
import statistics
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from breakout.config import NONSTOPS, GridRealConfig, NonstopConfig, state_path
from breakout.exchange import Instrument, LivePosition, round_to_step
from breakout.grid_avg import DAY, FEE, FILLED, H4, NO_ENTRY, NO_PAUSE, SETTLE_MS, TAKE, drops, filled_of, parts_usd, qty_of, rsi
from breakout.grid_kp import next_deal_ts
from breakout.indicators import ema

if TYPE_CHECKING:
    from breakout.exchange import BybitClient
    from breakout.grid_real import GridBook, ModelStart, OrderSpec, RealGrid
    from breakout.real import RealReport
    from breakout.universe import Klines

WEEK, MONDAY = 7 * DAY, 4 * DAY                 # 01.01.1970 — четверг, первый понедельник — через 4 дня
WEEKDAYS = ("понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье")
MONTH = 180                                     # свечей 4 ч в 30 днях
TIDE_DAYS, TIDE_TOP, TIDE_KNOWN = 60, 100, 15
MIN_DAY24 = 5e4                                 # оборот 24 ч, ниже которого свечи не запрашиваются
FAILS_MAX = 15                                  # столько монет могут не ответить; больше — неделя не выбирается, повтор через 5 минут
QUEUE = 24                                      # запасных монет: первая может быть занята другим модулем
SPLIT = math.log(3)                             # разрыв цены между свечами больше — пересчёт монеты, а не движение
NOT_COINS = frozenset({"ETHBTC", "BTCDOM", "DEFI", "FOOTBALL", "BLUEBIRD", "XAU", "XAG", "XPT", "XPD", "CL", "BZ"})
TIME, OFF, FROZEN = "неделя кончилась", "модуль выключен", "лишний объём в сделке — нужен разбор"
CUT = "убыток на конец суток"
PLANNED = (TIME, OFF, CUT, NO_PAUSE, NO_ENTRY)   # после такого конца место свободно без разбора


def model_cfg(model: str) -> NonstopConfig:
    if model not in NONSTOPS:
        raise ValueError(f"nonstop: {model} нет в NONSTOPS")
    return NONSTOPS[model]


def way(a: NonstopConfig) -> int:
    """1 — зарабатывает на росте, −1 — на падении."""
    if a.side not in ("LONG", "SHORT"):
        raise ValueError(f"nonstop: сторона {a.side} — нужна LONG или SHORT")
    return 1 if a.side == "LONG" else -1


# ───────────────────────── сделка ─────────────────────────

def plan(a: NonstopConfig, inst: Instrument, base: float) -> tuple[list[tuple[float, float]], float]:
    """Ордера сделки от цены входа — (цена, монет), [0] — вход, — и цена стопа: там сделка с комиссиями теряет stop_share
    депозита. Докупки дальше стопа не ставятся."""
    k = way(a)
    out: list[tuple[float, float]] = []
    paid = coins = 0.0
    stop = 0.0 if k > 0 else math.inf
    for d, usd in zip(drops(a), parts_usd(a)):
        price = base * (1 - k * d)
        if k * (price - stop) <= 0:
            break
        qty = qty_of(inst, price, usd, a.min_order)
        out.append((price, qty))
        paid, coins = paid + price * qty, coins + qty
        stop = (paid * (1 + k * FEE) - k * a.deposit * a.stop_share) / (coins * (1 - k * FEE))
    return out, stop


def size(cfg: GridRealConfig, st: "ModelStart", inst: Instrument, price: float, equity: float, book: "GridBook",
         now: int) -> "RealGrid | str":
    from breakout.grid_real import RealGrid, live
    a = model_cfg(cfg.model)
    worst = a.deposit * a.stop_share
    busy = sum(s.model == cfg.model for s in live(book)) + len(load_state(a).paused)
    if worst * (busy + 1) > cfg.nav_cap * equity:
        return f"стопы мест {busy + 1} × ${worst:.0f} > {100 * cfg.nav_cap:.0f}% капитала ${equity:.2f}"
    orders, stop = plan(a, inst, price)
    total = sum(x * q for x, q in orders)
    if total > 1.1 * sum(parts_usd(a)[:len(orders)]):
        return f"лот крупный: сделка ${total:.0f} вместо ${sum(parts_usd(a)[:len(orders)]):.0f}"
    s = RealGrid(book.next_id, cfg.kind, cfg.model, st.ref, st.symbol, a.side, now, st.end_ts, price, 0.0, 0.0, 0.0,
                 orders[0][0] * orders[0][1], worst, notional=total,
                 note=f"{a.title} до {stamp(st.end_ts)}, вход{entry_text(a)}: ${orders[0][0] * orders[0][1]:.2f}, докупок {len(orders) - 1} до "
                      f"{100 * (orders[-1][0] / price - 1):+.0f}%, стоп {100 * (stop / price - 1):+.0f}%, тейк {100 * way(a) * a.take:+g}%")
    s.stop_frac = abs(stop / price - 1)
    return s


def entry_text(a: NonstopConfig) -> str:
    return " сразу" if a.rsi_level is None else f" при RSI 4 ч > {a.rsi_level:g}"


def take_frac(s: "RealGrid", now: int) -> float:
    a = model_cfg(s.model)
    return a.easy_take if a.easy_days and s.deal_ts and now - s.deal_ts >= a.easy_days * DAY else a.take


def want(s: "RealGrid", here: LivePosition | None, inst: Instrument, now: int) -> dict[str, "OrderSpec"]:
    """Нужные лимитки: тейк на всю позицию (первым — он важнее) и все недобранные докупки по порядку."""
    from breakout.grid_real import OrderSpec
    if here is None or s.first <= 0:
        return {}
    a = model_cfg(s.model)
    add, close = ("Buy", "Sell") if way(a) > 0 else ("Sell", "Buy")
    tp = f"d{s.deal}tp"
    out = {tp: OrderSpec(tp, close, here.avg_price * (1 + way(a) * take_frac(s, now)), here.size, True)}
    if s.frozen:
        return out
    orders, _ = plan(a, inst, s.first)
    total = orders[0][1]
    for i, (price, target) in enumerate(orders[1:], start=1):
        tag = f"d{s.deal}s{i}"
        total += target
        left = min(target - filled_of(s, tag), total - here.size)          # выше плана позицию не выводим
        qty = round_to_step(left + inst.qty_step / 2, inst.qty_step, up=False)
        if left > (1 - FILLED) * target and qty >= inst.min_qty and qty * price >= inst.min_notional:
            out[tag] = OrderSpec(tag, add, price, qty, False)
    return out


def overfilled(s: "RealGrid", here: LivePosition, inst: Instrument) -> str | None:
    """Позиция больше всей сделки или докупка исполнена сверх объёма → причина."""
    orders, _ = plan(model_cfg(s.model), inst, s.first)
    for i, (_, target) in enumerate(orders[1:], start=1):
        got = filled_of(s, f"d{s.deal}s{i}")
        if got > 1.05 * target + inst.qty_step:
            return f"докупка {i} исполнена {got:g} при объёме {target:g}"
    most = sum(q for _, q in orders)
    return f"позиция {here.size:g} больше всей сделки {most:g}" if here.size > 1.02 * most + inst.qty_step else None


def exit_reason(s: "RealGrid", price: float, stopped: bool, now: int) -> str | None:
    beyond = way(model_cfg(s.model)) * (price - s.stop_px) <= 0
    if stopped or (s.deal_ts and s.first > 0 and beyond):
        return "STOP"
    return TIME if now >= s.end_ts else None


def day_lost(s: "RealGrid", here: LivePosition, price: float, now: int) -> bool:
    """Первая сверка новых суток: место с открытой сделкой и комиссиями потеряло day_cut депозита?"""
    a, day = model_cfg(s.model), now // DAY * DAY
    if not a.day_cut or s.day_ts == day or s.start_ts >= day:
        return False
    s.day_ts = day
    open_pnl = here.size * (way(a) * (price - here.avg_price) - FEE * (price + here.avg_price))
    return s.pnl + open_pnl <= -a.day_cut * a.deposit


def flat_reason(s: "RealGrid", stopped: bool) -> str | None:
    """Позиции нет, хотя сделка шла → чем она кончилась; None — биржа ещё не прислала исполнение, ждать сверку."""
    if stopped:
        return "STOP"
    if filled_of(s, f"d{s.deal}tp") > 0:
        return TAKE
    s.size_bad += 1
    if s.size_bad < 3:
        return None
    return NO_ENTRY if s.first <= 0 else "позиция закрыта не ботом (вручную / биржей)"


def ended(s: "RealGrid", client: "BybitClient", report: "RealReport") -> bool:
    """Позиции нет: после тейка место свободно со следующего часа, иначе неделя монеты закончена. → True — место свободно."""
    from breakout.grid_real import cancel_mine, finish, ingest
    if not s.deal_ts:
        return True
    reason = flat_reason(s, ingest(s, client))
    if reason is None:
        return False
    if reason != TAKE or s.frozen:
        finish(s, client, FROZEN if reason == TAKE else reason, report)
        return False
    cancel_mine(s, client)
    s.deals += 1
    s.deal_ts, s.first, s.size_bad, s.next_ts = 0, 0.0, 0, next_deal_ts(s.exec_ts)
    report.lines.append(f"✅ {model_cfg(s.model).title} {s.symbol}: тейк, сделок за неделю {s.deals}")
    return True


def position(s: "RealGrid", client: "BybitClient", here: LivePosition | None, price: float, report: "RealReport",
             halted: Callable[[str], str | None], now: int, feed: "Feed") -> LivePosition | None:
    """Позиция есть — вести; сделка кончилась — разобрать; место свободно — войти по сигналу. → позиция после шага."""
    from breakout.grid_real import TRIGGER, enabled, finish, here_of, prefix
    if here is not None:
        s.first, s.deal_ts, s.deal = s.first or here.avg_price, s.deal_ts or now, s.deal or 1
        if day_lost(s, here, price, now):
            finish(s, client, CUT, report)
            return None
        return here
    if not ended(s, client, report):
        return None
    if not enabled(s.model):
        finish(s, client, OFF, report)
        return None
    a = model_cfg(s.model)
    if now < s.next_ts or not hot(a, s.symbol, now, feed) or halted(s.model):
        return None
    inst = client.instrument(s.symbol)
    orders, stop = plan(a, inst, price)
    s.stop_frac, s.p0 = abs(stop / price - 1), price
    s.deal, s.deal_ts, s.first, s.size_bad = s.deal + 1, now, 0.0, 0
    client.set_leverage(s.symbol, a.leverage)
    client.open_market(s.symbol, a.side, orders[0][1], stop, TRIGGER, f"{prefix(s)}d{s.deal}b")
    here = here_of(s, client)
    if here is not None:
        s.first = here.avg_price
    report.lines.append(f"{'🟢' if way(a) > 0 else '🔴'} {a.title} {s.symbol}: {side_text(a)} {orders[0][1]:g} @ ≈{price:.6g}, стоп {stop:.6g}")
    return here


def side_text(a: NonstopConfig) -> str:
    return "лонг" if way(a) > 0 else "шорт"


def where(s: "RealGrid", now: int) -> str:
    a = model_cfg(s.model)
    head = f"до {stamp(s.end_ts)}, тейков {s.deals}"
    if not s.deal_ts:
        got = load_state(a).rsi.get(s.symbol)
        return f"{head}, ждёт следующий час" if a.rsi_level is None else f"{head}, ждёт RSI 4 ч > {a.rsi_level:g}" + (f" (сейчас {got[1]:.0f})" if got else "")
    done = sum(filled_of(s, f"d{s.deal}s{i}") > 0 for i in range(1, a.orders + 1))
    return (f"{head}, в {side_text(a)}е день {(now - s.deal_ts) / DAY:.1f}, докупок {done}, тейк {100 * way(a) * take_frac(s, now):+g}%, "
            f"стоп {s.stop_px:.6g}" + (", докупки сняты" if s.frozen else ""))


def stamp(ts: int) -> str:
    return time.strftime("%d.%m", time.gmtime(ts / 1000))


# ───────────────────────── состояние: неделя, паузы, тормоз ─────────────────────────

@dataclass
class NonstopState:
    week: int = 0                                             # день запуска, на который выбран рынок и монеты; 0 — ещё не выбирали
    share: float | None = None                                # доля монет топ-100 выше EMA50 дня
    ebb: bool = False
    btc: float | None = None                                  # рост BTC за 30 дней; None — модулю не нужен
    picks: list[str] = field(default_factory=list)            # очередь монет недели
    paused: dict[str, str] = field(default_factory=dict)      # монета → чем кончилась неделя
    rsi: dict[str, list[float]] = field(default_factory=dict)  # монета → [открытие идущей свечи 4 ч, RSI закрытой]
    brake_from: int = 0                                       # тормоз считает сессии с этого номера
    braked: bool = False


def load_state(a: NonstopConfig) -> NonstopState:
    file = Path(state_path(a.state_file))
    if not file.exists():
        return NonstopState()
    try:
        return NonstopState(**json.loads(file.read_text(encoding="utf-8")))
    except (ValueError, TypeError) as e:
        raise RuntimeError(f"{file.name} повреждён ({e}) — {a.title} не стартует, нужен разбор") from e


def save_state(a: NonstopConfig, st: NonstopState) -> None:
    """Пустые поля не пишутся: файл шорта должна прочитать и версия модуля до лонга."""
    file = Path(state_path(a.state_file))
    tmp = file.with_suffix(".tmp")
    tmp.write_text(json.dumps({k: v for k, v in asdict(st).items() if v is not None}, ensure_ascii=False), encoding="utf-8")
    tmp.replace(file)


def after_end(s: "RealGrid", reason: str, report: "RealReport") -> None:
    """Неделя кончилась не по плану — монета и место на паузе до разбора."""
    a = model_cfg(s.model)
    if reason == NO_ENTRY:
        report.alerts.append(f"⚠️ {a.title} {s.symbol}: {reason} — денег не потрачено, место свободно до следующего запуска")
    if reason == CUT:
        report.lines.append(f"🔻 {a.title} {s.symbol}: потеряно ≥ {100 * a.day_cut:.0f}% депозита на конец суток — место свободно до следующего запуска")
    st = load_state(a)
    if reason in PLANNED or s.symbol in st.paused:
        return
    st.paused[s.symbol] = reason
    save_state(a, st)
    report.alerts.append(f"🛑 {a.title} {s.symbol}: {reason}. Монета и место стоят до разбора; снять паузу — "
                         f"/breakout real avgok {s.symbol} confirm")


def owner_of(symbol: str) -> NonstopConfig | None:
    """Чей это тормоз или монета на паузе — для команды avgok."""
    return next((a for a in NONSTOPS.values() if symbol == a.brake_name or symbol in load_state(a).paused), None)


def holds(symbol: str) -> bool:
    """Команда avgok — про нон-стоп?"""
    return owner_of(symbol) is not None


def resume(symbol: str) -> str:
    from breakout.grid_real import load_book
    a = owner_of(symbol)
    if a is None:
        waiting = [s for x in NONSTOPS.values() for s in load_state(x).paused]
        raise ValueError(f"{symbol} не на паузе. На паузе: {', '.join(waiting) or 'никого'}")
    st = load_state(a)
    if symbol == a.brake_name:
        st.brake_from, st.braked = load_book().next_id, False
        save_state(a, st)
        return f"Тормоз снят ({a.title}): просадка считается заново, монеты — в ближайший {days_text(a)}."
    why = st.paused.pop(symbol)
    save_state(a, st)
    return f"Пауза {symbol} снята ({a.title}, {why}). Место займёт монета, выбранная в ближайший {days_text(a)}."


def days_text(a: NonstopConfig, between: str = " или ") -> str:
    return between.join(WEEKDAYS[d] for d, _ in a.starts)


def fallen(book: "GridBook", model: str, since: int) -> float:
    """Насколько закрытые недели упали от своего максимума, $."""
    total = peak = 0.0
    for s in book.sessions:
        if s.model == model and s.status == "closed" and s.id >= since:
            total += s.pnl
            peak = max(peak, total)
    return peak - total


def start_blocker(cfg: GridRealConfig, symbol: str, busy: int) -> str | None:
    paused = load_state(model_cfg(cfg.model)).paused
    if symbol in paused:
        return f"монета на паузе ({paused[symbol]}) — /breakout real avgok {symbol} confirm"
    if busy + len(paused) >= cfg.max_sessions:
        return f"занято мест {busy}, на паузе {len(paused)}, всего {cfg.max_sessions}"
    return None


def suits(a: NonstopConfig, ebb: bool, btc: float | None) -> bool:
    """Рынок для модуля: шорт — отлив, лонг — прилив; если задан порог, BTC за 30 дней вырос больше него."""
    if ebb != (way(a) < 0):
        return False
    return a.btc_month is None or btc is not None and btc > a.btc_month


def market_text(a: NonstopConfig, st: NonstopState) -> str:
    text = f"{stamp(st.week)}: выше EMA50 дня {st.share:.0%} монет — {'отлив' if st.ebb else 'прилив'}"
    if a.btc_month is not None and st.btc is not None:
        text += f", BTC за 30 дней {st.btc:+.0%} (нужно больше {a.btc_month:+.0%})"
    return text + (f"; очередь: {', '.join(st.picks[:8])}" if suits(a, st.ebb, st.btc) else " — молчит")


def state_lines(model: str) -> list[str]:
    a = model_cfg(model)
    st = load_state(a)
    head = market_text(a, st) if st.week else f"рынок и монеты — в ближайший {days_text(a)} после 00:00 UTC"
    return [f"    {head}", *([f"    🛑 тормоз: новых недель нет — /breakout real avgok {a.brake_name} confirm"] if st.braked else []),
            *(f"    🛑 {s} на паузе: {why} — /breakout real avgok {s} confirm" for s, why in st.paused.items())]


def when_text(a: NonstopConfig) -> str:
    market = "отлив" if way(a) < 0 else "прилив" + (f", если BTC за 30 дней вырос больше чем на {a.btc_month:.0%}" if a.btc_month is not None else "")
    return f"Монеты выбираются в {days_text(a, ' и ')} в 00:00 UTC (03:00 МСК) и только в {market}"


def ask_text(module: str, cfg: GridRealConfig) -> str:
    """Что спросить у владельца перед включением REAL."""
    a = model_cfg(module)
    return (f"{side_text(a)} до {cfg.max_sessions} монет, ${a.deposit:.0f} ×{a.leverage} на каждую, стоп — минус ${a.deposit * a.stop_share:.0f} на монету, "
            f"сверх общего лимита риска 8%. {when_text(a)}")


def enable_text(module: str, cfg: GridRealConfig, equity: float) -> str:
    a = model_cfg(module)
    worst = a.deposit * a.stop_share * cfg.max_sessions
    cut = f"; на конец суток потеряно {100 * a.day_cut:.0f}% депозита — место закрывается до следующего запуска" if a.day_cut else ""
    return (f"💰 REAL включён: {module} ({side_text(a)}). До {cfg.max_sessions} монет, на каждую ${a.deposit:.0f} ×{a.leverage}; стоп на бирже — минус "
            f"${a.deposit * a.stop_share:.0f} на монету, если у всех сразу — ${worst:.0f} ({100 * worst / equity:.0f}% капитала ${equity:,.2f}), "
            f"в общий лимит риска не входит{cut}. {when_text(a)}; вход{entry_text(a)}; после стопа место стоит до /breakout real avgok МОНЕТА.")


# ───────────────────────── рынок и монеты ─────────────────────────

@dataclass(frozen=True)
class Feed:
    """Откуда модуль берёт данные (в тестах — подделка)."""
    turnover24h: Callable[[], dict[str, float]]
    klines: Callable[[str, str, int], "Klines"]              # монета, интервал, длина бара мс → закрытые бары
    funding: Callable[[str, int, int], list[float]]          # монета, с какого и по какой момент → ставки
    instrument: Callable[[str], Instrument]
    not_crypto: Callable[[], set[str]]


def live_feed(client: "BybitClient | None") -> Feed:
    from breakout.data import funding_history
    from breakout.grid_avg import not_crypto
    from breakout.universe import bybit_klines, bybit_turnover24h
    return Feed(bybit_turnover24h, bybit_klines, lambda s, a, b: funding_history(s, a - 1, b).rate, client.instrument, not_crypto)


def hot(a: NonstopConfig, symbol: str, now: int, feed: Feed) -> bool:
    """RSI 4 ч последней закрытой свечи выше порога (порога нет — вход сразу); свечи монеты читаются раз в 4 часа."""
    if a.rsi_level is None:
        return True
    bar = now // H4 * H4
    if now - bar < SETTLE_MS:                                  # биржа ещё дописывает закрытую свечу
        return False
    st = load_state(a)
    got = st.rsi.get(symbol)
    if got is None or got[0] != bar:
        bars = [b for b in feed.klines(symbol, "240", H4).closed if b.t < bar]
        if not bars or bars[-1].t != bar - H4:
            return False
        got = st.rsi[symbol] = [bar, round(rsi([b.c for b in bars])[-1], 2)]
        save_state(a, st)
    return got[1] > a.rsi_level


@dataclass(frozen=True)
class Coin:
    """Монета на открытии дня запуска."""
    name: str
    days: dict[int, tuple[float, bool]]                       # сутки → (оборот, выше ли EMA50 дня)
    fits: bool                                                # входит в круг
    marks: dict[str, float]                                   # признаки; чего нет в истории — нет в словаре


def look(a: NonstopConfig, name: str, k: "Klines", start: int) -> Coin | None:
    """Признаки монеты по свечам 4 ч, закрытым до start; None — истории мало или цену пересчитали."""
    bars = [b for b in k.closed if b.t < start]
    turn = k.turnover[:len(bars)]
    if len(bars) <= max(MONTH, a.line) or bars[-1].t != start - H4:
        return None
    if any(abs(math.log(b.o / p.c)) > SPLIT for p, b in zip(bars, bars[1:])):
        return None
    line = ema([b.c for b in bars], a.line)
    days = {}
    for i in range(len(bars), max(len(bars) - 6 * TIDE_DAYS, a.line, MONTH) - 1, -1):
        t = bars[i - 1].t + H4
        if t % DAY == 0:
            days[t] = (6 * statistics.median(turn[i - MONTH:i]), bars[i - 1].c > line[i - 1])
    price = next((b.o for b in [*k.closed[len(bars):], *([k.forming] if k.forming else [])] if b.t == start), bars[-1].c)
    month, wide = max(sum(turn[-MONTH:]) / 30, 1.0), statistics.fmean(b.h / b.l - 1 for b in bars[-84:])
    marks = {"turn7": sum(turn[-42:]) / 7 / month, "turn1": sum(turn[-6:]) / month, "line": price / line[-1] - 1, "range": wide}
    marks |= {mark: price / bars[-n].o - 1 for mark, n in (("week", 42), ("two_weeks", 84), ("month", MONTH), ("two_months", 360)) if len(bars) >= n}
    turnover, above = days[start]
    lively = wide * math.sqrt(6) >= a.min_range
    return Coin(name, days, lively and turnover >= a.min_turn and above == (way(a) > 0), marks)


def tide(coins: list[Coin], start: int) -> tuple[float, bool]:
    """(доля монет топ-100 выше EMA50 дня на start, отлив ли): прилив — с 50% и до падения ниже 40%."""
    wet, share = False, None
    for t in range(start - (TIDE_DAYS - 1) * DAY, start + 1, DAY):
        first = sorted((c.days[t] for c in coins if t in c.days and c.days[t][0] > 0), key=lambda x: -x[0])[:TIDE_TOP]
        share = sum(up for _, up in first) / len(first) if len(first) >= TIDE_KNOWN else None
        wet = share is not None and (share >= 0.5 or wet and share >= 0.4)
    if share is None:
        raise RuntimeError(f"рынок не посчитан: монет со свечами {len(coins)}")
    return share, not wet


def ranked(pool: list[Coin], marks: tuple[tuple[str, int], ...]) -> list[str]:
    """Монеты круга по сумме мест в признаках marks: место от 0 до 1, нет данных — 0.5."""
    score = {c.name: 0.0 for c in pool}
    for mark, sign in marks:
        known = sorted((c for c in pool if mark in c.marks), key=lambda c: c.marks[mark])
        place = {c.name: (i + 0.5) / len(known) for i, c in enumerate(known)}
        for name in score:
            score[name] += sign * place.get(name, 0.5)
    return sorted(score, key=lambda s: (-score[s], s))


def with_funding(c: Coin, feed: Feed, start: int) -> Coin:
    rates = feed.funding(c.name, start - 14 * DAY, start - 1)
    return Coin(c.name, c.days, c.fits, c.marks | {"funding": sum(rates) / 14}) if len(rates) >= 30 else c


def asked(names: list[str], read: Callable[[str], Coin | None], failed: list[str]) -> list[Coin]:
    """Монеты по одной; кто не ответил — в failed, их больше FAILS_MAX — сбой: неделя выберется при следующей сверке."""
    out = []
    for s in names:
        try:
            c = read(s)
        except (RuntimeError, ValueError) as e:
            failed.append(f"{s}: {str(e)[:60]}")
            if len(failed) > FAILS_MAX:
                raise RuntimeError(f"монеты не выбраны, не ответили {len(failed)}: {'; '.join(failed[:3])}") from e
            continue
        if c is not None:
            out.append(c)
    return out


def btc_month(a: NonstopConfig, coins: list[Coin]) -> float | None:
    """Рост BTC за 30 дней к дню запуска; модулю без порога не нужен."""
    if a.btc_month is None:
        return None
    btc = next((c for c in coins if c.name == "BTC"), None)
    if btc is None:
        raise RuntimeError("рынок не посчитан: нет свечей BTC")
    return round(btc.marks["month"], 4)


def survey(a: NonstopConfig, feed: Feed, start: int) -> tuple[float, bool, float | None, list[str]]:
    """Рынок и очередь монет на открытие дня запуска: (доля выше EMA50 дня, отлив ли, BTC за 30 дней, монеты). Свечи в памяти не держим."""
    skip, day24 = feed.not_crypto() | NOT_COINS, feed.turnover24h()
    failed: list[str] = []
    names = sorted(s for s, v in day24.items() if s not in skip and v >= MIN_DAY24)
    coins = asked(names, lambda s: look(a, s, feed.klines(s, "240", H4), start), failed)
    share, ebb = tide(coins, start)
    btc = btc_month(a, coins)
    pool = {c.name: c for c in coins if c.fits and c.name != "BTC"} if suits(a, ebb, btc) else {}
    if any(mark == "funding" for mark, _ in a.marks):
        pool = {c.name: c for c in asked(list(pool), lambda s: with_funding(pool[s], feed, start), failed)}
    return share, ebb, btc, ranked(list(pool.values()), a.marks)[:QUEUE]


def launch(a: NonstopConfig, now: int) -> tuple[int, int]:
    """Последний день запуска к моменту now и сколько мест он открывает."""
    monday = (now - MONDAY) // WEEK * WEEK + MONDAY
    return max((t + d * DAY, seats) for t in (monday - WEEK, monday) for d, seats in a.starts if t + d * DAY <= now)


def model_starts(cfg: GridRealConfig, now: int, feed: Feed, report: "RealReport", book: "GridBook") -> list["ModelStart"]:
    """День запуска, рынок подходит: монеты на места этого дня по очереди. Выбор — один раз; места с истёкшим сроком должны закрыться."""
    from breakout.grid_real import ModelStart, live
    a = model_cfg(cfg.model)
    start, seats = launch(a, now)
    if not SETTLE_MS <= now - start <= cfg.start_late_ms:
        return []
    mine, st = [s for s in live(book) if s.model == cfg.model], load_state(a)
    if any(s.end_ts <= now for s in mine) or st.braked:
        return []
    if fallen(book, cfg.model, st.brake_from) >= a.brake:
        st.braked = True
        save_state(a, st)
        report.alerts.append(f"🛑 {a.title}: закрытые недели упали от максимума на ${fallen(book, cfg.model, st.brake_from):.0f} — новых недель нет до "
                             f"разбора; снять — /breakout real avgok {a.brake_name} confirm")
        return []
    if st.week != start:
        st.share, st.ebb, st.btc, st.picks = survey(a, feed, start)
        st.week, st.rsi = start, {}
        save_state(a, st)
        report.lines.append(f"📋 {a.title}: {market_text(a, st)}")
    opened = sum(s.model == cfg.model and s.ref.endswith(str(start)) and s.reason not in (NO_ENTRY, OFF) for s in book.sessions)
    free = min(seats - opened, cfg.max_sessions - len(mine) - len(st.paused))
    skip = {*st.paused, *(s.symbol for s in mine)}
    todo = [s for s in st.picks if s not in skip and ref_of(a, s, start) not in book.seen]
    return [ModelStart(ref_of(a, s, start), s, start, start + a.days * DAY) for s in todo[:max(free, 0)]]


def ref_of(a: NonstopConfig, symbol: str, start: int) -> str:
    """Метка запуска в списке разобранных; у шорта — как до появления лонга."""
    return f"{'N' if way(a) < 0 else 'L+'}{symbol}{start}"
