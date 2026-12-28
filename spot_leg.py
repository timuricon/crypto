"""
Спотовые ноги REAL (S2, раунд 141; владелец 17.11 «да, лимит $500», 25.11 «спот-ноги делаем»).

Лонг модуля с real_spot (C41r, LAG-F, 4H, золотой крест BTC) покупается на споте вместо перпа, если: владелец включил спот
  (/breakout real spot on; пока не включал — все лонги на перпе, 27.12), у монеты есть спотовая пара Bybit,
  деньги под спот (сумма входа живых спот-ног + новая) ≤ spot_cap, свободных USDT хватает; иначе — перп, как раньше. Биржа отказала в
  покупке — та же сделка на перпе.
  Смысл: у долгих лонгов нет фандинга перпа (141: S2 1.75 против 1.70; 156b: вклад спот-ног +0.04 [+0.03; +0.05]).
Размер — тот же риск модуля / ширина стопа (без плеча: номинал платится целиком).
Стоп — условная продажа по рынку на бирже (StopOrder, цена срабатывания — последняя цена спота), объём — купленное
  за вычетом комиссии в монете; перенос — amend. Биржа подтверждает стоп не сразу: он перечитывается, потом ставится заново (459);
  не поставился и тогда — нога закрывается по рынку.
Факты входа и выхода — исполнения биржи (execution/list); результат — (выход − вход) × объём − комиссии продажи и покупки
  (покупку биржа берёт монетой: она в объёме, но не в цене входа).
Модуль не импортирует real.py (нет цикла): уровень стопа считает real.stop_target (передаётся как target_of —
  после факта входа, как у перпа: начальный стоп — от фактического входа).
"""
from __future__ import annotations

import re
import time
from collections.abc import Callable
from typing import TYPE_CHECKING

from breakout import journal
from breakout.config import MODULES, SIDE_MARK, SPOT_CAP_SHARE, SPOT_CAP_USD, ModuleConfig
from breakout.engine import Position
from breakout.exchange import BybitClient, SpotFill, round_to_step

if TYPE_CHECKING:
    from breakout.real import RealReport

VENUE = "spot"
LIVE = ("opening", "open", "closing")
FLAG = "spot_longs"                   # real_account: "1" — лонги на споте; нет записи или "0" — на перпе (владелец 27.12)
CHECKED = "spot_checked"              # real_account: когда на настоящей бирже сработал стоп спота (live_check_spot)
READ_RETRIES, READ_PAUSE = 5, 1.0
CASH_PAD = 1.01                       # запас свободных USDT к сумме входа (округление, комиссия)
NO_FILL_MS = 30 * 60_000              # покупка без исполнений дольше — «error» (рыночный ордер спота исполняется сразу)
STUCK_GAP = 0.01                      # цена ниже стопа больше чем на 1%, а условный ордер ещё стоит — биржа его не исполнила
UNSURE = {10000, 10016, 170001, 170007, 170032}   # ответ биржи «не знаю» (сбой, время вышло): ордер мог уйти
TRIGGER_TRIES = 15                    # проверка на деньгах: столько раз подождать, пока биржа продаст по стопу сама


def _now_ms() -> int:
    return int(time.time() * 1000)


def is_spot(pos: Position) -> bool:
    return pos.real_venue == VENUE


def links(pos: Position) -> tuple[str, ...]:
    """Префиксы orderLinkId ордеров ноги: покупка, стопы, продажи (BO1E не совпадает с BO10E)."""
    return f"BO{pos.id}E", f"BO{pos.id}S", f"BO{pos.id}X"


def allowed() -> bool:
    """Выключатель владельца: пока спот не включён, все лонги — на перпе."""
    return journal.account_get(FLAG) == "1"


def switch(on: bool) -> str:
    """Команда владельца: /breakout real spot on | off."""
    if on and not journal.account_get(CHECKED):
        raise ValueError("сначала проверка минимальными лотами: /breakout real spotcheck XRP confirm (на счёте нужны свободные ~$12)")
    journal.account_set(FLAG, "1" if on else "0")
    if on:
        return ("✅ Спот включён: новые лонги CRYPTO_4H и золотого креста BTC — на споте, пока хватает денег и лимита, иначе на перпе. "
                "Выключить — /breakout real spot off")
    return "✅ Спот выключен: все новые лонги — на перпе. Открытые спот-сделки доживут до своих выходов."


def status_line() -> str:
    return "  лонги: " + ("на споте, пока хватает денег и лимита, иначе на перпе" if allowed() else "все на перпе (спот выключен)")


def spot_capital() -> float:
    """Деньги в живых спот-ногах (по цене входа; «opening» — по объёму заявки), $."""
    return sum((p.real_qty or 0) * (p.real_entry or p.entry or 0)
               for m in MODULES for p in journal.load_real(m, LIVE) if is_spot(p))


def spot_cap(equity: float) -> float:
    """Лимит денег под спот, $ (171): доля капитала, но не меньше SPOT_CAP_USD."""
    return max(SPOT_CAP_USD, SPOT_CAP_SHARE * equity)


def spot_blocker(cfg: ModuleConfig, pos: Position, client: BybitClient, notional: float, equity: float) -> str | None:
    """Почему эта нога не на споте (None — на споте)."""
    if not cfg.real_spot or pos.direction != "LONG":
        return "модуль / сторона без спота"
    if not allowed():
        return "спот выключен владельцем"
    if client.spot_instrument(pos.symbol) is None:
        return "нет спотовой пары"
    if spot_capital() + notional > spot_cap(equity):
        return f"лимит спота ${spot_cap(equity):.0f} занят"
    if client.coin_balance("USDT") < notional * CASH_PAD:
        return "мало свободных USDT"
    return None


def refused(error: str) -> bool:
    """Биржа ответила отказом: ордера точно нет. Нет ответа или сбой у самой биржи — неизвестно."""
    code = re.search(r"retCode=(\d+)", error)
    return code is not None and int(code[1]) not in UNSURE


def open_spot(cfg: ModuleConfig, pos: Position, client: BybitClient, qty: float,
              target_of: Callable[[Position], float], report: RealReport) -> bool:
    """Купить на споте. → False: биржа отказала, ордера нет — сделку можно открыть на перпе."""
    pos.real_venue, pos.real_status, pos.real_entry_ts = VENUE, "opening", _now_ms() - 1_000
    pos.real_qty = qty                     # заявка: в лимите спота и риске счёта до факта (аудит Qwen 25.11)
    journal.save_position(pos)
    try:
        client.spot_market(pos.symbol, "Buy", qty, f"BO{pos.id}E")
    except Exception as e:
        if not refused(str(e)):
            raise                          # ордер мог уйти: разберёт сверка
        pos.real_venue = pos.real_status = pos.real_entry_ts = pos.real_qty = None
        journal.save_position(pos)
        report.alerts.append(f"{pos.symbol}: биржа не приняла покупку на споте ({str(e)[:120]}) — вход на перпе")
        return False
    adopt_spot(cfg, pos, client, target_of, report)
    return True


def adopt_spot(cfg: ModuleConfig, pos: Position, client: BybitClient, target_of: Callable[[Position], float],
               report: RealReport) -> None:
    """Покупка исполнена: факт в журнал, стоп на бирже."""
    fill = None
    for _ in range(READ_RETRIES):
        fill = client.spot_fills(pos.symbol, "Buy", pos.real_entry_ts or 0, (f"BO{pos.id}E",))
        if fill is not None:
            break
        time.sleep(READ_PAUSE)
    if fill is None:
        if _now_ms() - (pos.real_entry_ts or 0) < NO_FILL_MS:   # ещё «opening»: сверка повторит, нога в учёте
            if not pos.real_note:
                pos.real_note = "спот: исполнений пока нет"
                journal.save_position(pos)
                report.alerts.append(f"{pos.symbol}: спот — покупка отправлена, исполнений пока нет; сверка повторит")
            return
        pos.real_status, pos.real_note = "error", "спот: покупка не исполнилась за 30 мин — проверь вручную"
        pos.real_qty = None
        journal.save_position(pos)
        report.alerts.append(f"{pos.symbol}: {pos.real_note}")
        return
    inst = client.spot_instrument(pos.symbol)
    step = inst.qty_step if inst else 0.0
    pos.real_entry, pos.real_status, pos.real_fee = fill.avg, "open", buy_fee(fill)
    pos.real_qty = round_to_step(fill.qty - fill.fee_base, step, up=False)
    set_spot_stop(cfg, pos, client, target_of(pos), report)
    journal.save_position(pos)
    slip = 100 * (pos.real_entry / pos.entry - 1)
    from breakout.real import exit_text                    # локально: real.py импортирует этот модуль
    report.lines.append(f"{SIDE_MARK['LONG']} вход СПОТ {pos.symbol} {pos.real_qty:g} @ {pos.real_entry:.6g} (модель "
                        f"{pos.entry:.6g}, {slip_text(slip)}) | стоп {pos.real_stop or 0:.6g}{exit_text(cfg)}")


def buy_fee(fill: SpotFill) -> float:
    """Комиссия покупки, $: биржа берёт её купленной монетой."""
    return fill.fee_base * fill.avg + fill.fee_quote


def result(pos: Position, sold: SpotFill) -> float:
    """Итог ноги, $: продажи − цена проданного − обе комиссии."""
    return sold.qty * (sold.avg - (pos.real_entry or sold.avg)) - sold.fee_quote - (pos.real_fee or 0.0)


def slip_text(slip: float) -> str:
    """Вход на деле против цены модели, словами: знак у «хуже на -0.15%» путал (владелец, 26.12)."""
    if abs(slip) < 0.005:
        return "по цене модели"
    return f"{'хуже' if slip > 0 else 'лучше'} модели на {abs(slip):.2f}%"


def confirmed_stop(pos: Position, client: BybitClient, floor: float = 0.0) -> float | None:
    """Цена срабатывания стопа на бирже. Ордера нет или он ниже floor — перечитать: ответ биржи отстаёт от ордера и переноса."""
    got = None
    for attempt in range(READ_RETRIES):
        if attempt:
            time.sleep(READ_PAUSE)
        got = client.spot_stop_trigger(pos.symbol, pos.real_stop_id) if pos.real_stop_id else None
        if got is not None and got >= floor:
            break
    return got


def place_stop(pos: Position, client: BybitClient, target: float) -> None:
    """Новая условная продажа; её id — сразу в журнал: сбой после неё не должен оставить на бирже ничей стоп."""
    pos.real_stop_id = client.spot_stop(pos.symbol, pos.real_qty or 0, target, f"BO{pos.id}S{int(time.time())}")
    journal.save_position(pos)


def set_spot_stop(cfg: ModuleConfig, pos: Position, client: BybitClient, target: float, report: RealReport) -> None:
    """Поставить / перенести условную продажу на target и перечитать; цена уже ниже — продать по рынку. Старый ответ биржи — не
    повод продавать: сначала перечитать, потом поставить стоп заново."""
    if client.spot_last_price(pos.symbol) <= target:
        close_spot(cfg, pos, client, report, f"стоп {target:.6g} уже выше цены спота")
        return
    inst = client.spot_instrument(pos.symbol)
    tick = inst.tick if inst else 0.0
    want = round_to_step(target, tick, up=True)
    floor = want - tick / 2                                # стоп ниже нужного — риск больше задуманного
    if pos.real_stop_id and client.spot_stop_trigger(pos.symbol, pos.real_stop_id) is not None:
        client.spot_amend_stop(pos.symbol, pos.real_stop_id, target)
    else:
        place_stop(pos, client, target)
    got = confirmed_stop(pos, client, floor)
    if got is None or got < floor:
        if record_spot_exit(pos, client, "стоп на бирже", report):      # сработал, пока перечитывали
            return
        _drop_stop(pos, client)
        place_stop(pos, client, target)
        got = confirmed_stop(pos, client, floor)
    if got is None:
        close_spot(cfg, pos, client, report, "стоп спота не выставился")
        return
    if got < floor:
        close_spot(cfg, pos, client, report, f"стоп спота {got} ниже нужного {want:.6g}")
        return
    pos.real_stop = got


def close_spot(cfg: ModuleConfig, pos: Position, client: BybitClient, report: RealReport, why: str) -> None:
    """Продать остаток монеты ноги по рынку, стоп снять ПОСЛЕ продажи (аудит Qwen 25.11: сбой продажи не оставляет
    монету без стопа); «closed» — когда продажи покрыли объём ноги; остаток ниже минимума биржи — «closed» с пометкой
    «пыль» (без вечного «closing», которое держало бы автостоп)."""
    pos.real_status = "closing"
    journal.save_position(pos)
    if record_spot_exit(pos, client, why, report):
        _drop_stop(pos, client)
        return
    inst = client.spot_instrument(pos.symbol)
    left = min(pos.real_qty or 0, client.coin_balance(pos.symbol))
    qty = round_to_step(left, inst.qty_step if inst else 0.0, up=False)
    if inst is None or qty < inst.min_qty or qty * client.spot_last_price(pos.symbol) < inst.min_notional:
        _drop_stop(pos, client)
        finish_dust(pos, client, why, report)
        return
    try:
        sell(pos, client, qty)
    except Exception as e:
        report.alerts.append(f"{pos.symbol}: продажа спота не отправлена ({str(e)[:150]}) — стоп на месте, сверка повторит")
        return
    for _ in range(READ_RETRIES):
        if record_spot_exit(pos, client, why, report):
            _drop_stop(pos, client)
            return
        time.sleep(READ_PAUSE)
    report.alerts.append(f"{pos.symbol}: продажа спота отправлена, факта пока нет — сверка повторит")


def sell(pos: Position, client: BybitClient, qty: float) -> None:
    """Продажа по рынку; если биржа держит монету под условным ордером — снять стоп и продать."""
    link = f"BO{pos.id}X{int(time.time())}"
    try:
        client.spot_market(pos.symbol, "Sell", qty, link)
    except Exception:
        if not pos.real_stop_id:
            raise
        _drop_stop(pos, client)
        client.spot_market(pos.symbol, "Sell", qty, link + "b")


def _drop_stop(pos: Position, client: BybitClient) -> None:
    if pos.real_stop_id:
        client.spot_cancel(pos.symbol, pos.real_stop_id)


def finish_dust(pos: Position, client: BybitClient, why: str, report: RealReport) -> None:
    """Продавать нечего (остаток ниже минимума биржи): нога закрыта по тем продажам, что были."""
    sold = client.spot_fills(pos.symbol, "Sell", pos.real_entry_ts or 0, links(pos))
    pos.real_status = "closed"
    pos.real_exit_ts = sold.last_ts if sold else _now_ms()
    pos.real_exit_price = sold.avg if sold else None
    pos.real_pnl = result(pos, sold) if sold else None
    pos.real_note = "; ".join(x for x in (pos.real_note, why, "остаток ниже минимума биржи (пыль)") if x)
    journal.save_position(pos)
    report.alerts.append(f"{pos.symbol}: спот-нога закрыта, остаток ниже минимума биржи — пыль на счёте")


def record_spot_exit(pos: Position, client: BybitClient, why: str, report: RealReport) -> bool:
    """Продажи с момента входа покрыли ≥ 98% объёма ноги → нога закрыта (факт в журнал)."""
    sold = client.spot_fills(pos.symbol, "Sell", pos.real_entry_ts or 0, links(pos))
    if sold is None or sold.qty < 0.98 * (pos.real_qty or 0):
        return False
    pos.real_exit_price, pos.real_exit_ts, pos.real_status = sold.avg, sold.last_ts, "closed"
    pos.real_pnl = result(pos, sold)
    pos.real_note = "; ".join(x for x in (pos.real_note, why) if x)
    journal.save_position(pos)
    mark = "✅" if pos.real_pnl > 0 else "❌"
    report.lines.append(f"{mark} выход СПОТ {pos.symbol} @ {sold.avg:.6g} ({why}) | ${pos.real_pnl:+.2f} по бирже")
    return True


def reconcile_spot(cfg: ModuleConfig, pos: Position, client: BybitClient, target_of: Callable[[Position], float],
                   report: RealReport) -> None:
    """Сверка спот-ноги: вход без факта, незавершённое закрытие, сработавший или пропавший стоп."""
    if pos.real_status == "opening":
        adopt_spot(cfg, pos, client, target_of, report)
        return
    if pos.real_status == "closing":
        close_spot(cfg, pos, client, report, "повтор закрытия")
        return
    if pos.real_stop_id and client.spot_stop_trigger(pos.symbol, pos.real_stop_id) is not None:
        regrow(cfg, pos, client, target_of, report)
        if pos.real_status == "open" and pos.real_stop and client.spot_last_price(pos.symbol) < pos.real_stop * (1 - STUCK_GAP):
            close_spot(cfg, pos, client, report, f"цена ниже стопа {pos.real_stop:.6g}, а биржа его не исполнила")
        return
    if record_spot_exit(pos, client, "стоп на бирже", report):
        return
    if client.coin_balance(pos.symbol) < 0.98 * (pos.real_qty or 0):
        report.alerts.append(f"{pos.symbol}: монеты спот-ноги на счёте меньше объёма ноги, продаж нет — ручная сверка")
        return
    if confirmed_stop(pos, client) is not None:             # биржа показала его не с первого раза
        return
    pos.real_stop_id = None                                 # стопа нет, монета на месте — поставить заново
    report.alerts.append(f"{pos.symbol}: стоп спота пропал — ставлю заново")
    set_spot_stop(cfg, pos, client, target_of(pos), report)
    journal.save_position(pos)


REVIVE_MS = 7 * 86_400_000            # окно исполнений спота у Bybit — 7 дней


def revive(cfg: ModuleConfig, pos: Position, client: BybitClient, target_of: Callable[[Position], float],
           report: RealReport) -> None:
    """Спот «error»: покупка всё-таки нашлась (до 7 дней от отправки, не от сигнала модели) → под управление со стопом
    (аудит Qwen 25.11: иначе монеты без стопа и вне учёта)."""
    if _now_ms() - (pos.real_entry_ts or 0) > REVIVE_MS:
        return
    if client.spot_fills(pos.symbol, "Buy", pos.real_entry_ts or 0, (f"BO{pos.id}E",)) is None:
        return
    report.alerts.append(f"{pos.symbol}: спот — покупка нашлась после ошибки, беру под управление")
    pos.real_status = "opening"
    adopt_spot(cfg, pos, client, target_of, report)


def regrow(cfg: ModuleConfig, pos: Position, client: BybitClient, target_of: Callable[[Position], float],
           report: RealReport) -> None:
    """Покупка догрузилась после первого чтения (аудит Qwen 25.11): объём ноги и стоп — на весь купленный объём."""
    fill = client.spot_fills(pos.symbol, "Buy", pos.real_entry_ts or 0, (f"BO{pos.id}E",))
    inst = client.spot_instrument(pos.symbol)
    if fill is None or inst is None:
        return
    net = round_to_step(fill.qty - fill.fee_base, inst.qty_step, up=False)
    if net <= (pos.real_qty or 0) * 1.001 + inst.qty_step / 2:
        return
    report.alerts.append(f"{pos.symbol}: спот — куплено {net:g}, в ноге было {pos.real_qty:g}; стоп на весь объём")
    _drop_stop(pos, client)
    pos.real_qty, pos.real_entry, pos.real_fee, pos.real_stop_id = net, fill.avg, buy_fee(fill), None
    set_spot_stop(cfg, pos, client, target_of(pos), report)
    journal.save_position(pos)


def _wait(read: Callable[[], SpotFill | None]) -> SpotFill | None:
    """Перечитывать исполнения, пока биржа их не покажет."""
    for _ in range(READ_RETRIES):
        got = read()
        if got is not None:
            return got
        time.sleep(READ_PAUSE)
    return None


def _own_sale(symbol: str, client: BybitClient, qty: float, tick: float, t0: int) -> SpotFill | None:
    """Стоп на шаг ниже цены: биржа должна продать сама и подписать исполнение так, как его ищет бот. → None: цена не дошла, стоп снят."""
    link, since = f"BOSCHKT{t0}", _now_ms() - 1_000
    stop_id = client.spot_stop(symbol, qty, client.spot_last_price(symbol) - tick, link)
    for _ in range(TRIGGER_TRIES):
        time.sleep(READ_PAUSE)
        sold = client.spot_fills(symbol, "Sell", since, (link,))
        if sold is not None and sold.qty >= 0.98 * qty:
            return sold
        if client.spot_stop_trigger(symbol, stop_id) is not None:       # цена ушла вверх — стоп за ней
            client.spot_amend_stop(symbol, stop_id, client.spot_last_price(symbol) - tick)
    client.spot_cancel(symbol, stop_id)
    return None


def live_check_spot(symbol: str, client: BybitClient) -> str:
    """Проверка спота минимальными лотами: покупка двух частей → стоп −3% → перенос на −2% → снять стоп, первую часть продать по рынку →
    второй — стоп на шаг ниже цены, биржа продаёт сама (459)."""
    from core.config import IS_DRY_RUN
    if IS_DRY_RUN:
        raise ValueError("бот запущен в TRADE_MODE=DRY_RUN — проверочные ордера на биржу не отправляются")
    inst = client.spot_instrument(symbol)
    if inst is None:
        raise ValueError(f"{symbol}: спотовой пары нет")
    price, t0 = client.spot_last_price(symbol), _now_ms() - 1_000
    part = max(inst.min_qty, round_to_step(1.2 * inst.min_notional / price, inst.qty_step, up=True))
    steps = [f"🧪 проверка СПОТА {symbol}: 2 × {part:g} × {price:.6g} ≈ ${2 * part * price:.2f}"]
    client.spot_market(symbol, "Buy", 2 * part, f"BOSCHK{t0}")
    bought = _wait(lambda: client.spot_fills(symbol, "Buy", t0, (f"BOSCHK{t0}",)))
    if bought is None:
        return "\n".join(steps + ["❌ покупка отправлена, исполнений нет — проверь вручную"])
    have = round_to_step(bought.qty - bought.fee_base, inst.qty_step, up=False)
    steps.append(f"✅ куплено {bought.qty:g} @ {bought.avg:.6g}, на счёте после комиссии {have:g}")
    _check_stop(symbol, client, have, bought.avg, inst.tick, t0, steps)
    client.spot_market(symbol, "Sell", part, f"BOSCHKX{t0}")
    first = _wait(lambda: client.spot_fills(symbol, "Sell", t0, (f"BOSCHKX{t0}",)))
    steps.append(f"✅ половина продана по рынку: {first.qty:g} @ {first.avg:.6g}" if first
                 else "❌ продажа отправлена, исполнений нет — проверь вручную")
    rest = round_to_step(have - part, inst.qty_step, up=False)
    second = _own_sale(symbol, client, rest, inst.tick, t0)
    if second is not None:
        steps.append(f"✅ стоп сработал сам, биржа продала {second.qty:g} @ {second.avg:.6g}")
        if first and not any(x.startswith("❌") for x in steps):
            journal.account_set(CHECKED, str(t0))
    else:
        client.spot_market(symbol, "Sell", rest, f"BOSCHKY{t0}")
        second = _wait(lambda: client.spot_fills(symbol, "Sell", t0, (f"BOSCHKY{t0}",)))
        steps.append("⚠️ цена не дошла до стопа — остаток продан по рынку; повтори проверку" if second
                     else "❌ остаток не продался — проверь вручную")
    if first and second:
        paid = sum(x.qty * (x.avg - bought.avg) - x.fee_quote for x in (first, second)) - buy_fee(bought)
        steps.append(f"итог ${paid:+.4f} (комиссии)")
    return "\n".join(steps)


def _step(text: str, ready: Callable[[], bool]) -> str:
    """Строка проверки: ответила ли биржа как надо и с какого раза — ответ может отставать от ордера."""
    for n in range(1, READ_RETRIES + 1):
        if ready():
            return f"✅ {text}" + (f" (биржа показала с {n}-го раза)" if n > 1 else "")
        time.sleep(READ_PAUSE)
    return f"❌ {text}: биржа этого не показала"


def _check_stop(symbol: str, client: BybitClient, qty: float, price: float, tick: float, t0: int, steps: list[str]) -> None:
    """Стоп −3% → перенос на −2% → снятие."""
    stop_id = client.spot_stop(symbol, qty, price * 0.97, f"BOSCHKS{t0}")
    level = lambda: client.spot_stop_trigger(symbol, stop_id)                  # noqa: E731
    at = lambda share: abs((level() or 0.0) - round_to_step(price * share, tick, up=True)) <= tick / 2      # noqa: E731
    steps.append(_step("стоп −3% на бирже", lambda: at(0.97)))
    client.spot_amend_stop(symbol, stop_id, price * 0.98)
    steps.append(_step("стоп перенесён на −2%", lambda: at(0.98)))
    client.spot_cancel(symbol, stop_id)
    steps.append(_step("стоп снят", lambda: level() is None))


def follow_spot(cfg: ModuleConfig, pos: Position, client: BybitClient, target_of: Callable[[Position], float],
                report: RealReport) -> None:
    """Выход модели → продать; иначе подтянуть стоп к уровню модели."""
    if pos.status == "closed":
        close_spot(cfg, pos, client, report, f"выход модели ({pos.exit_reason})")
        return
    target = target_of(pos)
    inst = client.spot_instrument(pos.symbol)
    tick = inst.tick if inst else 0.0
    if pos.real_stop is None or abs(round_to_step(target, tick, up=True) - pos.real_stop) > tick / 2:
        set_spot_stop(cfg, pos, client, target, report)
        journal.save_position(pos)
