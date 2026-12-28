"""
Доступ к Bybit для REAL-слоя BREAKOUT (USDT-перпы; у монеты одна позиция или две стороны — breakout/sides.py).

Подпись и ключи — из broker.broker (старый бот, проверенный в REAL); логика BREAKOUT здесь своя:
  — стоп округляется к шагу цены инструмента, тип цены срабатывания задаётся модулем (Last/Mark/Index);
  — у каждого ордера свой orderLinkId: повтор после сбоя не откроет вторую позицию;
  — факт выхода — все записи closed-pnl символа с момента входа (у BREAKOUT нет частичных закрытий);
  — любая ошибка API — исключение BybitAPIError, «пусто» и «не смогли спросить» не смешиваются.
Спот (ноги S2, 25.11): покупка / продажа по рынку в базовой монете (marketUnit=baseCoin), стоп — условный ордер
  продажи (orderFilter=StopOrder, triggerPrice; у спота UTA меняется amend), факт — исполнения (execution/list).
Сетки (25.11, вариант А): лимитные ордера GTC с orderLinkId, открытые ордера и исполнения символа (execution/list).
Класс без глобального состояния; кеш параметров инструментов живёт в экземпляре.
"""
from __future__ import annotations

import json
import math
import time
from dataclasses import dataclass
from decimal import ROUND_DOWN, ROUND_UP, Decimal
from urllib.parse import urlencode

import requests

TIMEOUT = 15
NOT_MODIFIED = {34040, 110043}       # стоп/плечо не изменились — не ошибка
WINDOW_7D_MS = 7 * 86_400_000         # максимальное окно closed-pnl у Bybit
RATE_LIMITED = {10006, 10018}         # лимит частоты Bybit: чтение повторяется, ордер — нет (повтор только тем же id)
RATE_RETRIES, RATE_PAUSE_S = 2, 1.0
INSTRUMENT_TTL_S = 6 * 3600            # параметры инструмента перечитываются (аудит Qwen 25.11: сплит меняет шаг лота / цены)


@dataclass(frozen=True)
class Instrument:
    qty_step: float
    min_qty: float
    min_notional: float
    tick: float
    max_leverage: float


@dataclass(frozen=True)
class LivePosition:
    symbol: str          # без USDT
    direction: str       # LONG | SHORT
    size: float
    avg_price: float
    stop: float | None
    take: float | None = None


@dataclass(frozen=True)
class CloseFact:
    qty: float
    avg_exit: float
    pnl: float           # closedPnl биржи (с комиссиями)
    last_ts: int


@dataclass(frozen=True)
class SpotFill:
    """Исполнения спота за период одной стороны: объём (базовая монета), средняя цена, комиссии."""
    qty: float
    avg: float
    fee_base: float      # комиссия, удержанная в базовой монете (покупка)
    fee_quote: float     # комиссия в USDT (продажа)
    last_ts: int


@dataclass(frozen=True)
class Execution:
    """Исполнение перпа (execType=Trade): свой ордер — по orderLinkId; стоп позиции и чужие — без него."""
    exec_id: str
    link_id: str
    side: str            # Buy | Sell
    price: float
    qty: float
    ts: int
    opens: bool = False  # у монеты две стороны, и исполнение позицию открыло, а не закрыло


@dataclass(frozen=True)
class OpenOrder:
    link_id: str
    side: str
    price: float
    leaves: float        # неисполненный остаток


def _sym(symbol: str) -> str:
    s = symbol.upper()
    return s if s.endswith("USDT") else s + "USDT"


def round_to_step(value: float, step: float, up: bool) -> float:
    """Округление к шагу без ошибок двоичной дроби (Decimal)."""
    if step <= 0:
        return value
    q = (Decimal(str(value)) / Decimal(str(step))).quantize(Decimal(1), rounding=ROUND_UP if up else ROUND_DOWN)
    return float(q * Decimal(str(step)))


def fmt(value: float, step: float) -> str:
    decimals = max(0, -Decimal(str(step)).normalize().as_tuple().exponent) if step > 0 else 8
    return f"{value:.{decimals}f}"


class BybitClient:
    """Тонкая обёртка над приватным API Bybit v5 для REAL-слоя."""

    def __init__(self) -> None:
        self._instruments: dict[str, Instrument] = {}
        self._read_at: dict[str, float] = {}
        self._two: dict[str, bool] = {}       # символ → две стороны (лонг и шорт отдельно) или одна позиция

    # ── транспорт ──
    @staticmethod
    def _check(data: dict, what: str, ok: set[int] | None = None) -> dict:
        from broker.broker import BybitAPIError
        code = data.get("retCode")
        if code != 0 and code not in (ok or set()):
            raise BybitAPIError(f"{what}: retCode={code} {data.get('retMsg')}")
        return data

    def _get(self, path: str, params: dict[str, str | int], private: bool) -> dict:
        from broker.broker import BYBIT_PRIVATE, BYBIT_PUBLIC, BybitAPIError, _bybit_headers
        query = urlencode(params)
        base = BYBIT_PRIVATE if private else BYBIT_PUBLIC
        for attempt in range(RATE_RETRIES + 1):
            try:
                r = requests.get(f"{base}{path}?{query}", headers=_bybit_headers(query) if private else None,
                                 timeout=TIMEOUT)
                data = r.json()
            except Exception as e:
                raise BybitAPIError(f"{path}: {e}") from e
            if data.get("retCode") in RATE_LIMITED and attempt < RATE_RETRIES:
                time.sleep(RATE_PAUSE_S * (attempt + 1))    # чтение при лимите частоты — пауза и повтор (Qwen 25.11)
                continue
            return self._check(data, path)
        raise BybitAPIError(f"{path}: лимит частоты")

    def _post(self, path: str, body: dict, ok: set[int] | None = None) -> dict:
        from broker.broker import BYBIT_PRIVATE, BybitAPIError, _bybit_headers
        payload = json.dumps(body)
        try:
            r = requests.post(f"{BYBIT_PRIVATE}{path}", data=payload, headers=_bybit_headers(payload), timeout=TIMEOUT)
            return self._check(r.json(), f"{path} {body.get('symbol')}", ok)
        except BybitAPIError:
            if "positionIdx" in body:
                self._two.pop(body["symbol"], None)       # режим монеты могли сменить в приложении — в следующий раз спросить заново
            raise
        except Exception as e:
            raise BybitAPIError(f"{path}: {e}") from e

    def _pages(self, path: str, params: dict, max_pages: int = 20) -> list[dict]:
        """Все страницы приватного списка по nextPageCursor (аудит Qwen 25.11: было — только первые 100 записей)."""
        out, cursor = [], ""
        for _ in range(max_pages):
            res = self._get(path, params | ({"cursor": cursor} if cursor else {}), True)["result"]
            out += res.get("list", [])
            cursor = res.get("nextPageCursor") or ""
            if not cursor:
                return out
        raise ValueError(f"{path}: больше {max_pages} страниц — сузь окно")

    # ── чтение ──
    def _fresh(self, key: str) -> bool:
        return key in self._instruments and time.time() - self._read_at.get(key, 0.0) < INSTRUMENT_TTL_S

    def instrument(self, symbol: str) -> Instrument:
        sym = _sym(symbol)
        if not self._fresh(sym):
            items = self._get("/v5/market/instruments-info", {"category": "linear", "symbol": sym}, False)["result"]["list"]
            if not items:
                raise ValueError(f"{sym}: инструмент не найден на Bybit")
            lot, pf, lev = items[0]["lotSizeFilter"], items[0]["priceFilter"], items[0]["leverageFilter"]
            self._instruments[sym] = Instrument(float(lot["qtyStep"]), float(lot["minOrderQty"]),
                                                float(lot.get("minNotionalValue") or 5), float(pf["tickSize"]),
                                                float(lev["maxLeverage"]))
            self._read_at[sym] = time.time()
        return self._instruments[sym]

    def last_price(self, symbol: str) -> float:
        items = self._get("/v5/market/tickers", {"category": "linear", "symbol": _sym(symbol)}, False)["result"]["list"]
        price = float(items[0]["lastPrice"]) if items else 0.0
        if price <= 0:
            raise ValueError(f"{symbol}: нет цены")
        return price

    def trigger_price(self, symbol: str, trigger: str) -> float:
        """Цена того типа, по которому срабатывает стоп (LastPrice / MarkPrice / IndexPrice): проверки «стоп уже за
        ценой» — по ней (аудит Qwen 25.11: у акций стоп по MarkPrice, ночной прокол LastPrice не должен закрывать)."""
        field = {"LastPrice": "lastPrice", "MarkPrice": "markPrice", "IndexPrice": "indexPrice"}.get(trigger)
        if field is None:
            raise ValueError(f"неизвестный тип цены стопа {trigger}")
        items = self._get("/v5/market/tickers", {"category": "linear", "symbol": _sym(symbol)}, False)["result"]["list"]
        price = float(items[0].get(field) or 0) if items else 0.0
        if price <= 0:
            raise ValueError(f"{symbol}: нет цены {trigger}")
        return price

    def order_filled(self, symbol: str, link_id: str) -> float | None:
        """Исполненный объём своего ордера по orderLinkId (живые и недавние — realtime, старые — history);
        None — биржа такого ордера не знает."""
        for path in ("/v5/order/realtime", "/v5/order/history"):
            rows = self._get(path, {"category": "linear", "symbol": _sym(symbol), "orderLinkId": link_id},
                             True)["result"]["list"]
            if rows:
                return float(rows[0].get("cumExecQty") or 0)
        return None

    def hedge_mode(self) -> bool:
        """Счёт в режиме хеджирования (две позиции на символ)? Проверка по BTCUSDT — запись есть и без позиции."""
        rows = self._get("/v5/position/list", {"category": "linear", "symbol": "BTCUSDT"}, True)["result"]["list"]
        return any(str(r.get("positionIdx", 0)) != "0" for r in rows)

    def _ask_two(self, sym: str) -> bool:
        rows = self._get("/v5/position/list", {"category": "linear", "symbol": sym}, True)["result"]["list"]
        return any(str(r.get("positionIdx", 0)) != "0" for r in rows)

    def two_sided(self, symbol: str) -> bool:
        """У монеты лонг и шорт отдельно? Спрашивается один раз, дальше обновляют positions() и set_sides()."""
        sym = _sym(symbol)
        if sym not in self._two:
            self._two[sym] = self._ask_two(sym)
        return self._two[sym]

    def set_sides(self, symbol: str, two: bool) -> bool:
        """Попросить у биржи режим монеты; она меняет его, только пока по монете нет позиций и ордеров. → как стало на самом деле."""
        from broker.broker import BybitAPIError
        sym = _sym(symbol)
        self._two[sym] = self._ask_two(sym)
        if self._two[sym] != two:
            try:
                self._post("/v5/position/switch-mode", {"category": "linear", "symbol": sym, "mode": 3 if two else 0}, {110025})
                self._two[sym] = two              # принято или «уже так»
            except BybitAPIError:                 # монета занята, биржа не даёт или нет связи — работаем в том режиме, какой есть
                self._two[sym] = self._ask_two(sym)
        return self._two[sym]

    def _idx(self, symbol: str, direction: str) -> int:
        """Номер позиции в ордере: 0 — у монеты одна позиция, 1 — её лонг, 2 — её шорт."""
        if not self.two_sided(symbol):
            return 0
        return 1 if direction == "LONG" else 2

    def equity(self) -> float:
        """Капитал счёта с учётом открытых позиций (totalEquity, единый счёт)."""
        rows = self._get("/v5/account/wallet-balance", {"accountType": "UNIFIED"}, True)["result"]["list"]
        value = float(rows[0].get("totalEquity") or 0) if rows else 0.0
        if value <= 0:                     # аудит GLM 25.11: пустой ответ ≠ капитал 0 (иначе «просадка 100%» → закрыть всё)
            raise ValueError("биржа не вернула капитал счёта (пустой ответ) — проверка повторится")
        return value

    def transfers_since(self, start_ms: int, end_ms: int) -> float:
        """Чистый перевод денег в единый счёт за [start_ms, end_ms], $ (TRANSFER_IN − TRANSFER_OUT по USDT / USDC;
        журнал единого счёта, окна по 7 дней). Нужен автостопу от максимума: ввод и вывод — не прибыль и не убыток."""
        total, lo = 0.0, int(start_ms)
        while lo < end_ms:
            hi = min(int(end_ms), lo + WINDOW_7D_MS - 60_000)
            for kind in ("TRANSFER_IN", "TRANSFER_OUT"):
                cursor = ""
                while True:
                    params = {"accountType": "UNIFIED", "type": kind, "startTime": lo, "endTime": hi, "limit": 50} \
                        | ({"cursor": cursor} if cursor else {})
                    res = self._get("/v5/account/transaction-log", params, True)["result"]
                    sign = 1.0 if kind == "TRANSFER_IN" else -1.0   # знак — по типу, не по полю (аудит Qwen 25.11)
                    total += sign * sum(abs(float(r.get("change") or 0)) for r in res.get("list", [])
                                        if r.get("currency") in ("USDT", "USDC"))
                    cursor = res.get("nextPageCursor") or ""
                    if not cursor:
                        break
            lo = hi
        return total

    def margin_mode(self) -> str:
        """Режим маржи единого счёта: REGULAR_MARGIN (кросс), ISOLATED_MARGIN, PORTFOLIO_MARGIN."""
        return str(self._get("/v5/account/info", {}, True)["result"].get("marginMode", ""))

    def positions(self) -> dict[str, LivePosition]:
        """Позиции по местам (breakout/sides.py): «EDEN» — у монеты одна позиция, «EDEN:LONG» и «EDEN:SHORT» — две стороны."""
        out: dict[str, LivePosition] = {}
        cursor = ""
        while True:
            params = {"category": "linear", "settleCoin": "USDT", "limit": 200} | ({"cursor": cursor} if cursor else {})
            res = self._get("/v5/position/list", params, True)["result"]
            for p in res.get("list", []):
                size = float(p.get("size") or 0)
                if size <= 0:
                    continue
                stop = float(p["stopLoss"]) if p.get("stopLoss") not in (None, "", "0") else None
                name, direction = p["symbol"][:-4], "LONG" if p["side"] == "Buy" else "SHORT"
                self._two[p["symbol"]] = two = str(p.get("positionIdx", 0)) != "0"
                out[f"{name}:{direction}" if two else name] = LivePosition(name, direction, size, float(p["avgPrice"]), stop,
                                                                           float(p.get("takeProfit") or 0) or None)
            cursor = res.get("nextPageCursor") or ""
            if not cursor:
                return out

    def closed_since(self, symbol: str, start_ms: int, direction: str) -> CloseFact | None:
        """Все закрытия позиции direction по символу с момента start_ms (сумма записей closed-pnl).
        Bybit отдаёт окно не длиннее 7 дней — берутся последние 7 дней, но не раньше start_ms
        (сверка идёт каждые 5 минут, закрытие находится сразу после факта)."""
        close_side = "Sell" if direction == "LONG" else "Buy"
        now = int(time.time() * 1000)
        begin = max(int(start_ms), now - WINDOW_7D_MS + 60_000)
        rows = self._pages("/v5/position/closed-pnl", {"category": "linear", "symbol": _sym(symbol), "startTime": begin,
                                                       "endTime": now, "limit": 100})
        mine = [r for r in rows if r.get("side") == close_side and int(r.get("updatedTime", 0)) >= start_ms]
        qty = sum(float(r.get("closedSize") or r.get("qty") or 0) for r in mine)
        if not mine or qty <= 0:
            return None
        value = sum(float(r.get("cumExitValue") or 0) for r in mine)
        avg = value / qty if value > 0 else float(mine[0]["avgExitPrice"])
        return CloseFact(qty, avg, sum(float(r["closedPnl"]) for r in mine), max(int(r["updatedTime"]) for r in mine))

    # ── действия ──
    def set_leverage(self, symbol: str, leverage: int) -> None:
        lev = str(min(leverage, int(self.instrument(symbol).max_leverage)))
        self._post("/v5/position/set-leverage", {"category": "linear", "symbol": _sym(symbol),
                                                 "buyLeverage": lev, "sellLeverage": lev}, NOT_MODIFIED)

    def open_market(self, symbol: str, direction: str, qty: float, stop: float, trigger: str, link_id: str) -> str:
        inst = self.instrument(symbol)
        body = {"category": "linear", "symbol": _sym(symbol), "side": "Buy" if direction == "LONG" else "Sell",
                "orderType": "Market", "qty": fmt(qty, inst.qty_step), "positionIdx": self._idx(symbol, direction), "orderLinkId": link_id,
                "stopLoss": fmt(self.stop_price(symbol, direction, stop), inst.tick), "slTriggerBy": trigger,
                "tpslMode": "Full"}
        return self._post("/v5/order/create", body)["result"].get("orderId", "")

    def set_stop(self, symbol: str, direction: str, stop: float, trigger: str) -> None:
        inst = self.instrument(symbol)
        self._post("/v5/position/trading-stop", {
            "category": "linear", "symbol": _sym(symbol), "positionIdx": self._idx(symbol, direction), "tpslMode": "Full",
            "stopLoss": fmt(self.stop_price(symbol, direction, stop), inst.tick), "slTriggerBy": trigger}, NOT_MODIFIED)

    def take_price(self, symbol: str, direction: str, take: float) -> float:
        """Цель к шагу цены, ближе к входу: шорт — вверх, лонг — вниз."""
        return round_to_step(float(f"{take:.10g}"), self.instrument(symbol).tick, up=direction == "SHORT")

    def set_take(self, symbol: str, direction: str, take: float, trigger: str) -> None:
        """Цель на всю позицию: закрытие по рынку, когда цена дошла до уровня. Стоп не меняется."""
        self._post("/v5/position/trading-stop", {
            "category": "linear", "symbol": _sym(symbol), "positionIdx": self._idx(symbol, direction), "tpslMode": "Full",
            "takeProfit": fmt(take, self.instrument(symbol).tick), "tpTriggerBy": trigger}, NOT_MODIFIED)

    def close_market(self, symbol: str, direction: str, qty: float, link_id: str) -> str:
        inst = self.instrument(symbol)
        body = {"category": "linear", "symbol": _sym(symbol), "side": "Sell" if direction == "LONG" else "Buy",
                "orderType": "Market", "qty": fmt(qty, inst.qty_step), "positionIdx": self._idx(symbol, direction), "reduceOnly": True,
                "orderLinkId": link_id}
        return self._post("/v5/order/create", body)["result"].get("orderId", "")

    # ── лимитные ордера (сетки) ──
    def place_limit(self, symbol: str, side: str, qty: float, price: float, link_id: str, reduce_only: bool,
                    stop: float | None = None, trigger: str = "LastPrice") -> str:
        """Лимитка GTC; цена к шагу в пользу сетки: покупка — вниз, продажа — вверх (не хуже уровня модели).
        stop — стоп позиции в самом ордере (открывающие ордера сетки: позиция, набранная с нуля лимиткой, сразу под
        стопом, а не через 5 минут до сверки; аудит Qwen 25.11)."""
        inst = self.instrument(symbol)
        px = round_to_step(price, inst.tick, up=side == "Sell")
        direction = "LONG" if (side == "Buy") != reduce_only else "SHORT"      # чья это позиция: покупка-закрытие — шорта
        body = {"category": "linear", "symbol": _sym(symbol), "side": side, "orderType": "Limit",
                "qty": fmt(qty, inst.qty_step), "price": fmt(px, inst.tick), "timeInForce": "GTC", "positionIdx": self._idx(symbol, direction),
                "orderLinkId": link_id} | ({"reduceOnly": True} if reduce_only else {})
        if stop is not None and not reduce_only:
            body |= {"stopLoss": fmt(self.stop_price(symbol, direction, stop), inst.tick), "slTriggerBy": trigger,
                     "tpslMode": "Full"}
        return self._post("/v5/order/create", body)["result"].get("orderId", "")

    def cancel_order(self, symbol: str, link_id: str) -> None:
        self._post("/v5/order/cancel", {"category": "linear", "symbol": _sym(symbol), "orderLinkId": link_id},
                   {110001, 170213})                     # ордера уже нет (исполнен / снят) — не ошибка

    def cancel_all(self, symbol: str) -> None:
        self._post("/v5/order/cancel-all", {"category": "linear", "symbol": _sym(symbol)})

    def open_orders(self, symbol: str) -> dict[str, OpenOrder]:
        """Живые ордера символа (New / PartiallyFilled) по orderLinkId."""
        out: dict[str, OpenOrder] = {}
        cursor = ""
        while True:
            params = {"category": "linear", "symbol": _sym(symbol), "openOnly": 0, "limit": 50} \
                | ({"cursor": cursor} if cursor else {})
            res = self._get("/v5/order/realtime", params, True)["result"]
            for r in res.get("list", []):
                if r.get("orderStatus") in ("New", "PartiallyFilled") and r.get("orderLinkId"):
                    out[r["orderLinkId"]] = OpenOrder(r["orderLinkId"], r["side"], float(r["price"]),
                                                      float(r.get("leavesQty") or 0))
            cursor = res.get("nextPageCursor") or ""
            if not cursor:
                return out

    def executions(self, symbol: str, start_ms: int) -> list[Execution]:
        """Исполнения перпа по символу с start_ms (окна по 7 дней, страницы по 100), от старых к новым."""
        out: list[Execution] = []
        two = self.two_sided(symbol)
        now, lo = int(time.time() * 1000), int(start_ms)
        while lo < now:
            hi = min(now, lo + WINDOW_7D_MS - 60_000)
            cursor = ""
            while True:
                params = {"category": "linear", "symbol": _sym(symbol), "startTime": lo, "endTime": hi, "limit": 100} \
                    | ({"cursor": cursor} if cursor else {})
                res = self._get("/v5/execution/list", params, True)["result"]
                out += [Execution(r["execId"], r.get("orderLinkId") or "", r["side"], float(r["execPrice"]),
                                  float(r["execQty"]), int(r["execTime"]), two and r.get("closedSize") not in (None, "") and float(r["closedSize"]) == 0)
                        for r in res.get("list", []) if r.get("execType", "Trade") == "Trade"]
                cursor = res.get("nextPageCursor") or ""
                if not cursor:
                    break
            lo = hi
        return sorted(out, key=lambda e: (e.ts, e.exec_id))

    def stop_price(self, symbol: str, direction: str, stop: float) -> float:
        """Стоп к шагу цены, в сторону меньшего риска: лонг — вверх, шорт — вниз."""
        return round_to_step(stop, self.instrument(symbol).tick, up=direction == "LONG")

    # ── спот (ноги S2) ──
    def spot_instrument(self, symbol: str) -> Instrument | None:
        """Параметры спотовой пары или None — пары нет / не торгуется."""
        key = "spot:" + _sym(symbol)
        if not self._fresh(key):
            items = self._get("/v5/market/instruments-info", {"category": "spot", "symbol": _sym(symbol)},
                              False)["result"]["list"]
            if not items or items[0].get("status") != "Trading":
                return None
            lot, pf = items[0]["lotSizeFilter"], items[0]["priceFilter"]
            self._instruments[key] = Instrument(float(lot["basePrecision"]), float(lot["minOrderQty"]),
                                                float(lot.get("minOrderAmt") or 5), float(pf["tickSize"]), 1.0)
            self._read_at[key] = time.time()
        return self._instruments[key]

    def spot_last_price(self, symbol: str) -> float:
        """Последняя цена СПОТА (стоп спот-ноги срабатывает по ней; аудит Qwen 25.11: цена перпа — чужая)."""
        items = self._get("/v5/market/tickers", {"category": "spot", "symbol": _sym(symbol)}, False)["result"]["list"]
        price = float(items[0]["lastPrice"]) if items else 0.0
        if price <= 0:
            raise ValueError(f"{symbol}: нет цены спота")
        return price

    def spot_market(self, symbol: str, side: str, qty: float, link_id: str) -> str:
        inst = self.spot_instrument(symbol)
        if inst is None:
            raise ValueError(f"{symbol}: спотовой пары нет")
        body = {"category": "spot", "symbol": _sym(symbol), "side": side, "orderType": "Market",
                "qty": fmt(qty, inst.qty_step), "marketUnit": "baseCoin", "orderLinkId": link_id}
        return self._post("/v5/order/create", body)["result"].get("orderId", "")

    def spot_stop(self, symbol: str, qty: float, trigger: float, link_id: str) -> str:
        """Условная продажа по рынку при падении до trigger (шаг цены — вверх: стоп не дальше нужного)."""
        inst = self.spot_instrument(symbol)
        if inst is None:
            raise ValueError(f"{symbol}: спотовой пары нет")
        body = {"category": "spot", "symbol": _sym(symbol), "side": "Sell", "orderType": "Market",
                "qty": fmt(qty, inst.qty_step), "marketUnit": "baseCoin", "orderFilter": "StopOrder",
                "triggerPrice": fmt(round_to_step(trigger, inst.tick, up=True), inst.tick), "orderLinkId": link_id}
        return self._post("/v5/order/create", body)["result"].get("orderId", "")

    def spot_amend_stop(self, symbol: str, order_id: str, trigger: float) -> None:
        inst = self.spot_instrument(symbol)
        if inst is None:
            raise ValueError(f"{symbol}: спотовой пары нет")
        self._post("/v5/order/amend", {"category": "spot", "symbol": _sym(symbol), "orderId": order_id,
                                       "triggerPrice": fmt(round_to_step(trigger, inst.tick, up=True), inst.tick)},
                   NOT_MODIFIED)

    def spot_cancel(self, symbol: str, order_id: str) -> None:
        self._post("/v5/order/cancel", {"category": "spot", "symbol": _sym(symbol), "orderId": order_id,
                                        "orderFilter": "StopOrder"}, {170213, 110001})   # уже нет — не ошибка

    def spot_stop_trigger(self, symbol: str, order_id: str) -> float | None:
        """Цена срабатывания живого условного ордера или None — ордера нет (сработал / отменён)."""
        rows = self._get("/v5/order/realtime", {"category": "spot", "symbol": _sym(symbol), "orderId": order_id,
                                                "orderFilter": "StopOrder"}, True)["result"]["list"]
        live = [r for r in rows if r.get("orderStatus") in ("Untriggered", "New")]
        return float(live[0]["triggerPrice"]) if live else None

    def coin_balance(self, coin: str) -> float:
        rows = self._get("/v5/account/wallet-balance", {"accountType": "UNIFIED", "coin": coin.upper()},
                         True)["result"]["list"]
        coins = rows[0].get("coin", []) if rows else []
        return sum(float(c.get("walletBalance") or 0) for c in coins if c.get("coin") == coin.upper())

    def spot_fills(self, symbol: str, side: str, start_ms: int,
                   links: tuple[str, ...] | None = None) -> SpotFill | None:
        """Исполнения спота стороны side с момента start_ms (последние 7 дней) → объём, средняя, комиссии.
        links — только ордера с orderLinkId, начинающимся с одного из префиксов, и без orderLinkId (сработавший
        условный ордер); чужие ордера бота / приложения с другим id не смешиваются с ногой (аудит Qwen 25.11)."""
        now = int(time.time() * 1000)
        begin = max(int(start_ms), now - WINDOW_7D_MS + 60_000)
        rows = self._pages("/v5/execution/list", {"category": "spot", "symbol": _sym(symbol), "startTime": begin,
                                                  "endTime": now, "limit": 100})
        mine = [r for r in rows if r.get("side") == side and int(r.get("execTime", 0)) >= start_ms
                and (links is None or not r.get("orderLinkId") or str(r["orderLinkId"]).startswith(links))]
        qty = sum(float(r["execQty"]) for r in mine)
        if not mine or qty <= 0:
            return None
        base = _sym(symbol)[:-4]
        fee_base = sum(float(r.get("execFee") or 0) for r in mine if r.get("feeCurrency") == base)
        fee_quote = sum(float(r.get("execFee") or 0) for r in mine if r.get("feeCurrency") != base)
        avg = sum(float(r["execQty"]) * float(r["execPrice"]) for r in mine) / qty
        return SpotFill(qty, avg, fee_base, fee_quote, max(int(r["execTime"]) for r in mine))


def sized_qty(inst: Instrument, price: float, target_qty: float, round_up_max: float) -> tuple[float, str]:
    """Объём к шагу лота. Меньше минимума биржи — округлить до минимума, если риск ≤ round_up_max × целевого.
    → (qty, пояснение); qty = 0 — сделку пропустить."""
    qty = round_to_step(target_qty, inst.qty_step, up=False)
    min_qty = max(inst.min_qty, round_to_step(inst.min_notional / price, inst.qty_step, up=True))
    if qty >= min_qty:
        return qty, ""
    if target_qty > 0 and min_qty / target_qty <= round_up_max:
        return min_qty, f"объём округлён до минимума биржи (риск ×{min_qty / target_qty:.2f})"
    ratio = min_qty / target_qty if target_qty > 0 else math.inf
    return 0.0, f"минимальный лот даёт риск ×{ratio:.1f} от целевого — пропуск"
