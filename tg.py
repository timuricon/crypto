"""
Telegram-меню BREAKOUT: кнопка в главном меню + команда /breakout [status|on|off|trades] [МОДУЛЬ].

  /breakout                 — статус всех модулей
  /breakout on [МОДУЛЬ]     — включить (все или один) и слать уведомления в этот чат
  /breakout off [МОДУЛЬ]    — выключить
  /breakout trades [МОДУЛЬ] — последние закрытые сделки
  /breakout real            — REAL: модули, капитал, автостоп, открытые позиции на бирже
  /breakout real money      — сколько заработал каждый модуль на бирже и обычно ли это
  /breakout real on|off МОДУЛЬ — включить/выключить REAL модуля (выключение: новых входов нет, открытые ведутся)
    сетки: /breakout real on GRID_MAJORS confirm (A7), /breakout real on SHORT_GRID_K confirm (K)
  /breakout real reset confirm — после автостопа: новый старт REAL от текущего капитала
  /breakout real drop СИМВОЛ confirm — снять ногу без позиции и без факта закрытия (бот стоял > 7 дней)
  /breakout real closeall confirm — закрыть все REAL-ноги по рынку и выключить REAL (в том числе при автостопе входов)
  /breakout real spotcheck СИМВОЛ confirm — проверка спота минимальным лотом (покупка, стоп, перенос, продажа)
  /breakout real spot on|off — лонги CRYPTO_4H и золотого креста BTC на споте или на перпе (по умолчанию — на перпе)
  /breakout real check СИМВОЛ confirm — проверка связки с биржей минимальным лотом (вход, стоп, закрытие, факт)
  /breakout real sides on|off — лонг и шорт на одной монете; сначала проверка: /breakout real sides test СИМВОЛ confirm
Читает только журнал BREAKOUT; старые стратегии не затрагиваются (кроме автостопа счёта — он останавливает всё).
"""
from __future__ import annotations

import os
import statistics as st
import time
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING

from breakout import journal, real
from breakout.config import (AVG_GRIDS, BASKETS, LADDERS, LONG_GRIDS, MODULES, NONSTOPS, PROVALS, PUMPS, REAL_KILL_DRAWDOWN, REAL_KILL_HARD,
                             REBOUNDS, SHORT_GRIDS, SIDE_MARK, STOCK_GRIDS, STOCK_XSECS, TREND_GRIDS)
from breakout.data import exchange_price
from breakout.engine import Position
from breakout.ladder import DCA_SAFETY, GRID_ORDERS, REASON_RU, LadderRow, load_dca, load_grid

if TYPE_CHECKING:
    from breakout.exchange import BybitClient

SendFn = Callable[[int, str], None]
SendKeyboardFn = Callable[[int, str, list[list[dict]]], None]
TRADES_LIMIT = 15
MESSAGE_LIMIT = 3500
CALLBACK_PREFIX = "breakout|"
CONFIRM_TTL_S = 300                    # кнопка «Да, включить REAL» действует 5 минут
# Владелец (аудит v11): команды BREAKOUT принимаются только из его чата; без этой строки в .env управление закрыто.
OWNER_ENV = "BREAKOUT_OWNER_CHAT_ID"
ENV_FILE = Path(__file__).resolve().parent.parent / ".env"
READ_ACTIONS = frozenset({"menu", "modules", "status", "trades"})


def _env_value(path: Path, key: str) -> str | None:
    """Одно значение из .env (остальные строки не читаются в память как настройки и никуда не выводятся)."""
    if not path.exists():
        return None
    for line in path.read_text(encoding="utf-8").splitlines():
        name, sep, value = line.partition("=")
        if sep and name.strip() == key:
            return value.strip().strip("'\"") or None
    return None


def owner_chat() -> int | None:
    raw = os.environ.get(OWNER_ENV) or _env_value(ENV_FILE, OWNER_ENV)
    if raw is None:
        return None
    try:
        return int(raw)
    except ValueError as e:
        raise ValueError(f"{OWNER_ENV} в .env должен быть числом (id чата), сейчас: {raw!r}") from e


def access(chat_id: int, control: bool) -> str | None:
    """None — можно; "" — чужой чат (молча игнорировать); текст — отказ с пояснением. Аудит Qwen 25.11: без владельца
    закрыто и чтение (позиции, балансы); id группы (отрицательный) не принимается — кнопки были бы у всех участников."""
    owner = owner_chat()
    if owner is not None and owner < 0:
        return (f"{OWNER_ENV} в .env — id группы ({owner}); нужен id личного чата владельца, управление закрыто"
                if chat_id == owner else "")
    if owner is not None:
        return None if chat_id == owner else ""
    return (f"управление BREAKOUT закрыто: впиши в .env строку {OWNER_ENV}={chat_id} (id этого чата) "
            f"и перезапусти бота")
MENU_TEXT = (
    "🧭 <b>BREAKOUT</b> — трендовая стратегия пробоя канала (отдельно от старых, DRY)\n"
    "Акции (D1, лонг при BULL у QQQ): пробой 20 дней, стоп 2 ATR, вход сразу по цене Bybit.\n"
    "Крипта 4H (BTC-режим): канал 120 баров ≈ 20 дней, стоп 5 ATR; лонг пропускается при фандинге > 0.03%/8ч.\n"
    "Акции в NEUTRAL у QQQ (сама акция в BULL) — только наблюдение.\n"
    "STOCK_55 — акции, канал 55/20 дней (вторая система «черепах») — только наблюдение.\n"
    "Выход — трейлинг по экстремуму, безубыток после +2R. Крипта D1 — только наблюдение.\n"
    "STOCK_YOUNG — токены без истории на бирже (pre-IPO, не США, свежие IPO) по свечам Bybit: пробой 20 дней, "
    "без фильтра рынка — только наблюдение.\n"
    "STOCK_DIP — покупка провала акций при NEUTRAL у QQQ (стоп 2 ATR, выход через 10 дней) — только наблюдение.\n"
    "STOCK_DIP_UP — то же, но только у бумаг выше EMA200 (в своём росте) — наблюдение для сравнения с DIP.\n"
    "STOCK_ASIA — Корея и Гонконг: пробой 20 дней по дневкам биржи, лонг при BULL своего индекса (KOSPI, Hang Seng), "
    "цены пересчитаны в токен Bybit — только наблюдение.\n"
    "REBOUND_SHORT — шорт «слома отскока» альтов топ-100 при BTC BEAR (раунд 40 B, у порога) — только наблюдение.\n"
    "REBOUND_LONG — лонг альта топ-100, вышедшего из BEAR в отскок, при BTC BULL (раунд 41); в журнале место и рост "
    "от дна 90 дней. DRY — все сигналы; REAL (если включён) — только C41r (рост от дна ≤ 28%), не больше 20 позиций.\n"
    "YOUNG_SHORT — шорт альта топ-100, вышедшего из BEAR в отскок, в молодом BTC BEAR (≤ 9 дней): стоп 2 ATR, выход "
    "через 5 дней после входа (раунд 47b, у порога) — только наблюдение.\n"
    "YOUNG_SHORT_4H — тот же шорт на свечах 4H: альт топ-100 на 4H вышел из BEAR в отскок при молодом BTC BEAR (≤ 9 "
    "дней), стоп 2 ATR 4H, выход через 60 свечей (10 дней; раунд 428). DRY — все сигналы; REAL (если включён) — только "
    "когда после BULL у BTC прошло больше 60 дней (раунд 411).\n"
    "LAG_DEEP — лонг альта топ-100 в BEAR в первый день глубокого отката BTC (ниже EMA200): аварийный стоп 2 ATR, "
    "выход через 30 дней (раунд 48b). DRY — все сигналы; REAL (если включён) — только вариант F (BTC ниже максимума 30 дней меньше чем на 2 ATR), "
    "не больше 10 позиций.\n"
    "DCA_BULL — бот усреднения N40bull: до 3 ботов на монетах топ-100 с наибольшим ростом за 20 дней, новые — только при "
    "BTC BULL; докупки до −24.7%, тейк +2%, стоп −40% — только наблюдение.\n"
    "GRID_DEEP — сетка A7 только при глубоком откате BTC (ниже EMA200): шаг 0.5 ATR, тейк 0.5 ATR, коридор ±4 ATR, "
    "до 7 дней — только наблюдение.\n"
    "GRID_SHALLOW — та же сетка A7, но при мелком откате BTC (ниже EMA50, выше EMA200; раунд 60e, у порога) — только "
    "наблюдение.\n"
    "PUMP_FUNDING — прострел +50% за сутки при фандинге ≤ −0.9% (все перпы): после отката 20% и подтверждения — "
    "виртуальный лонг-бот с докупками (плечо 3, до −30%, тейк 5%, 7 дней), если цена не выше дневной EMA20 × 1.6 "
    "(раунд 181e) — только наблюдение, итог в % депозита бота.\n"
    "Кружок позиции — направление: 🟢 лонг, 🔴 шорт (⚪ — ждёт входа); итог выхода — ✅ плюс / ❌ минус.\n"
    "Кнопка модуля — вкл/выкл; уведомления приходят в чат, где модуль включён.\n"
    "💰 REAL — кнопки внизу (включение — с подтверждением); проверка связи с биржей: /breakout real check СИМВОЛ."
)


def _all_modules() -> list[str]:
    return [*MODULES, *LADDERS, *BASKETS, *REBOUNDS, *SHORT_GRIDS, *LONG_GRIDS, *TREND_GRIDS, *PROVALS, *STOCK_XSECS, *PUMPS,
            *STOCK_GRIDS, *AVG_GRIDS, *NONSTOPS]


def send_blocks(chat_id: int, blocks: list[str], send: SendFn) -> None:
    """Блоки модулей — сообщениями до MESSAGE_LIMIT символов по границам блоков: деление посреди HTML-тега Telegram
    отвергает (статус 13 модулей длиннее одного сообщения)."""
    chunk = ""
    for block in blocks:
        if chunk and len(chunk) + 2 + len(block) > MESSAGE_LIMIT:
            send(chat_id, chunk)
            chunk = ""
        chunk = f"{chunk}\n\n{block}" if chunk else block
    if chunk:
        send(chat_id, chunk)


def _resolve_modules(arg: str | None) -> list[str]:
    if arg is None or arg.lower() == "all":
        return _all_modules()
    name = arg.upper()
    if not name.startswith("BREAKOUT_"):
        name = "BREAKOUT_" + name
    if name not in _all_modules():
        raise ValueError(f"нет модуля {arg}. Есть: {', '.join(_all_modules())}")
    return [name]


def _fmt_ts(ts: float | int | None, ms: bool = True) -> str:
    if not ts:
        return "—"
    sec = ts / 1000 if ms else ts
    return datetime.fromtimestamp(sec, tz=timezone.utc).strftime("%d.%m %H:%M UTC")


def _closed_stats(module: str) -> str:
    closed = journal.load_positions(module, ("closed",))
    if not closed:
        return "закрытых сделок нет"
    rs = [p.r_net for p in closed]
    wins = sum(1 for r in rs if r > 0)
    pnl = sum(p.pnl_usd for p in closed)
    return (f"закрыто {len(closed)} | WR {100 * wins / len(closed):.0f}% | "
            f"ср.R {st.mean(rs):+.2f} | итого ${pnl:+.2f}")


def _position_line(p: Position) -> str:
    if p.status == "pending":
        return f"  ⚪ {p.direction} {p.symbol} — ждёт входа (сигнал {_fmt_ts(p.signal_ts)})"
    price = exchange_price(p.symbol)
    now_r = f"{p.unrealized_r(price):+.2f}R" if price else "—"
    if price and (price <= p.stop if p.direction == "LONG" else price >= p.stop):
        now_r += " — стоп пробит, выход по стопу (уведомление — в течение 5 минут или на закрытии бара)"
    be = " BE" if p.be_done else ""
    return (f"  {SIDE_MARK[p.direction]} {p.symbol} вход {p.entry:.6g} | стоп {p.stop:.6g}{be} | "
            f"сейчас {now_r}")


def _ladder_closed_stats(module: str) -> str:
    closed = journal.load_ladders(module, ("closed", "settling"))
    if not closed:
        return "закрытых нет"
    pnl = [r.pnl_usd or 0.0 for r in closed]
    bad = sum(1 for r in closed if r.reason in ("STOP", "LIQ"))
    return (f"закрыто {len(closed)} | в плюсе {100 * sum(x > 0 for x in pnl) / len(pnl):.0f}% | итого "
            f"${sum(pnl):+.2f} | стопов и ликвидаций {bad}")


def _ladder_line(row: LadderRow) -> str:
    if row.status == "pending":
        return f"  ⚪ {row.symbol} — ждёт старта (решение {_fmt_ts(row.signal_ts)})"
    price = exchange_price(row.symbol)
    if row.kind == "dca":
        cyc, _ = load_dca(row.state)
        now = f"${cyc.value(price):+.2f}" if price else "—"
        return (f"  🟢 {row.symbol} с {_fmt_ts(row.start_ts)} | докупок {cyc.filled}/{DCA_SAFETY} | средняя {cyc.avg:.6g} "
                f"| сейчас {now}")
    s, _ = load_grid(row.state)
    now = f"${s.unrealized(price):+.2f}" if price else "—"
    deal = f"докупок {s.deal.filled}/{GRID_ORDERS}" if s.deal else "без сделки"
    return (f"  🟢 {row.symbol} с {_fmt_ts(row.start_ts)} | тейков {s.deals}, {deal} | часов {s.bars}/{s.max_bars} "
            f"| сейчас {now}")


def ladder_status(module: str) -> str:
    state = journal.get_state(module)
    cfg = LADDERS[module]
    active = journal.load_ladders(module, ("pending", "open"))
    what = "ботов" if cfg.kind == "dca" else "сессий"
    lines = [f"<b>{module}</b> {'🟢 вкл' if state.enabled else '⏸ выкл'} (DRY, только наблюдение) | режим "
             f"{state.last_regime or '—'} | цикл {_fmt_ts(state.last_run, ms=False)}",
             f"  баланс ${state.balance:.2f} (старт ${cfg.start_balance:.0f}) | {what} {len(active)}/{cfg.slots}",
             f"  {_ladder_closed_stats(module)}"]
    if cfg.depth_cuts is not None:
        lines.append(f"  {depth_compare(module)}")
    if state.last_error:
        lines.append(f"  ⚠️ {state.last_error}")
    lines.extend(_ladder_line(r) for r in active)
    return "\n".join(lines)


def depth_compare(module: str) -> str:
    """Закрытые сессии: итог с размером по глубине падения (180) и тот же без него (итог / множитель из note)."""
    import re
    rows = journal.load_ladders(module, ("closed", "settling"))
    with_rule, flat, n = 0.0, 0.0, 0
    for r in rows:
        m = re.search(r"размер ×([0-9.]+)", r.note or "")
        if m is None or r.pnl_usd is None:
            continue
        with_rule, flat, n = with_rule + r.pnl_usd, flat + r.pnl_usd / float(m.group(1)), n + 1
    return (f"размер по глубине (180): сессий {n}, итог ${with_rule:+.2f}, без правила было бы ${flat:+.2f}" if n
            else "размер по глубине (180): закрытых сессий с правилом пока нет")


def ladder_trades(module: str) -> str:
    rows = journal.load_ladders(module, ("closed", "settling"), limit=TRADES_LIMIT)
    if not rows:
        return f"<b>{module}</b>: закрытых нет"
    lines = [f"<b>{module}</b> — последние {len(rows)}"]
    for r in rows:
        fills = f"докупок {r.fills}" if r.kind == "dca" else f"тейков {r.fills}"
        lines.append(f"  {_fmt_ts(r.end_ts)} {r.symbol} ({REASON_RU.get(r.reason, r.reason)}) {fills} "
                     f"${(r.pnl_usd or 0):+.2f}" + (" (фандинг досчитывается)" if r.status == "settling" else ""))
    return "\n".join(lines)


def avg_status(module: str) -> str:
    """Бот усреднения и нон-стоп: DRY нет, только REAL — строки сеток о нём."""
    from breakout import grid_real
    lines, mine = [], False
    for x in grid_real.status_lines():
        mine = x.startswith(f"  {module} ") or mine and x.startswith("    ")
        lines += [x] if mine else []
    return f"<b>{module}</b> (только REAL)\n" + "\n".join(lines)


def avg_trades(module: str) -> str:
    from breakout import grid_real
    done = [s for s in grid_real.load_book().sessions if s.model == module and s.status == "closed"][-TRADES_LIMIT:]
    return "\n".join([f"<b>{module}</b> — закрытых сделок {len(done)}",
                      *(f"  {_fmt_ts(s.close_ts)} {s.symbol} ({s.reason}) ${s.pnl:+.2f}" for s in done)])


def module_status(module: str) -> str:
    if module in LADDERS:
        return ladder_status(module)
    if module in BASKETS:
        return basket_status(module)
    if module in REBOUNDS:
        return rebound_status(module)
    if module in SHORT_GRIDS:
        return shortgrid_status(module)
    if module in LONG_GRIDS:
        return longgrid_status(module)
    if module in TREND_GRIDS:
        return trendgrid_status(module)
    if module in STOCK_GRIDS:
        return stockgrid_status(module)
    if module in PROVALS:
        return proval_status(module)
    if module in STOCK_XSECS:
        return xsec_status(module)
    if module in PUMPS:
        return pump_status(module)
    if module in AVG_GRIDS or module in NONSTOPS:
        return avg_status(module)
    state = journal.get_state(module)
    cfg = MODULES[module]
    active = journal.load_positions(module, ("open", "pending"))
    role = "" if cfg.real_candidate else ", только наблюдение"
    mode = "DRY + 💰REAL" if state.real else f"DRY{role}"
    head = (f"<b>{module}</b> {'🟢 вкл' if state.enabled else '⏸ выкл'} ({mode}) | режим "
            f"{state.last_regime or '—'} | цикл {_fmt_ts(state.last_run, ms=False)}")
    lines = [head,
             f"  баланс ${state.balance:.2f} (старт ${cfg.start_balance:.0f}) | позиций "
             f"{len(active)}/{cfg.max_positions}",
             f"  {_closed_stats(module)}"]
    if state.last_error:
        lines.append(f"  ⚠️ {state.last_error}")
    lines.extend(_position_line(p) for p in active)
    return "\n".join(lines)


def basket_status(module: str) -> str:
    from breakout import basket
    state = journal.get_state(module)
    head = (f"<b>{module}</b> {'🟢 вкл' if state.enabled else '⏸ выкл'} (DRY, только наблюдение) | BTC "
            f"{state.last_regime or '—'} | цикл {_fmt_ts(state.last_run, ms=False)}")
    lines = [head, basket.status_text(BASKETS[module])]
    if state.last_error:
        lines.append(f"  ⚠️ {state.last_error}")
    return "\n".join(lines)


def rebound_status(module: str) -> str:
    from breakout import rebound
    state = journal.get_state(module)
    lines = [f"<b>{module}</b> {'🟢 вкл' if state.enabled else '⏸ выкл'} (DRY, только наблюдение) | цикл "
             f"{_fmt_ts(state.last_run, ms=False)}", rebound.status_text(REBOUNDS[module])]
    if state.last_error:
        lines.append(f"  ⚠️ {state.last_error}")
    return "\n".join(lines)


def shortgrid_status(module: str) -> str:
    from breakout import short_grid
    state = journal.get_state(module)
    lines = [f"<b>{module}</b> {'🟢 вкл' if state.enabled else '⏸ выкл'} (DRY, только наблюдение) | цикл "
             f"{_fmt_ts(state.last_run, ms=False)}", short_grid.status_text(SHORT_GRIDS[module])]
    if state.last_error:
        lines.append(f"  ⚠️ {state.last_error}")
    return "\n".join(lines)


def longgrid_status(module: str) -> str:
    from breakout import long_grid
    state = journal.get_state(module)
    lines = [f"<b>{module}</b> {'🟢 вкл' if state.enabled else '⏸ выкл'} (DRY, только наблюдение) | цикл "
             f"{_fmt_ts(state.last_run, ms=False)}", long_grid.status_text(LONG_GRIDS[module])]
    if state.last_error:
        lines.append(f"  ⚠️ {state.last_error}")
    return "\n".join(lines)


def trendgrid_status(module: str) -> str:
    from breakout import trend_grid
    state = journal.get_state(module)
    lines = [f"<b>{module}</b> {'🟢 вкл' if state.enabled else '⏸ выкл'} (DRY, только наблюдение) | цикл "
             f"{_fmt_ts(state.last_run, ms=False)}", trend_grid.status_text(TREND_GRIDS[module])]
    if state.last_error:
        lines.append(f"  ⚠️ {state.last_error}")
    return "\n".join(lines)


def stockgrid_status(module: str) -> str:
    from breakout import stock_grid
    state = journal.get_state(module)
    lines = [f"<b>{module}</b> {'🟢 вкл' if state.enabled else '⏸ выкл'} (DRY, только наблюдение) | цикл "
             f"{_fmt_ts(state.last_run, ms=False)}", stock_grid.status_text(STOCK_GRIDS[module])]
    if state.last_error:
        lines.append(f"  ⚠️ {state.last_error}")
    return "\n".join(lines)


def proval_status(module: str) -> str:
    from breakout import proval
    state = journal.get_state(module)
    lines = [f"<b>{module}</b> {'🟢 вкл' if state.enabled else '⏸ выкл'} (DRY, только наблюдение) | цикл "
             f"{_fmt_ts(state.last_run, ms=False)}", proval.status_text(PROVALS[module])]
    if state.last_error:
        lines.append(f"  ⚠️ {state.last_error}")
    return "\n".join(lines)


def pump_status(module: str) -> str:
    from breakout import pump
    state = journal.get_state(module)
    lines = [f"<b>{module}</b> {'🟢 вкл' if state.enabled else '⏸ выкл'} (DRY, только наблюдение) | цикл "
             f"{_fmt_ts(state.last_run, ms=False)}", pump.status_text(PUMPS[module])]
    if state.last_error:
        lines.append(f"  ⚠️ {state.last_error}")
    return "\n".join(lines)


def xsec_status(module: str) -> str:
    from breakout import stock_xsec
    state = journal.get_state(module)
    lines = [f"<b>{module}</b> {'🟢 вкл' if state.enabled else '⏸ выкл'} (DRY, только наблюдение) | цикл "
             f"{_fmt_ts(state.last_run, ms=False)}", stock_xsec.status_text(STOCK_XSECS[module])]
    if state.last_error:
        lines.append(f"  ⚠️ {state.last_error}")
    return "\n".join(lines)


def trades_text(module: str) -> str:
    if module in PUMPS:
        from breakout import pump
        return pump.trades_text(PUMPS[module], TRADES_LIMIT)
    if module in STOCK_XSECS:
        from breakout import stock_xsec
        hist = stock_xsec.load_state(STOCK_XSECS[module]).history[-120::21]
        return f"<b>{module}</b> — стоимость по месяцам:\n" + ("\n".join(f"  {d}: ${v:,.2f}" for d, v in hist) or "  нет")
    if module in PROVALS:
        from breakout import proval
        return proval.trades_text(PROVALS[module], TRADES_LIMIT)
    if module in LONG_GRIDS:
        from breakout import long_grid
        return long_grid.trades_text(LONG_GRIDS[module], TRADES_LIMIT)
    if module in TREND_GRIDS:
        from breakout import trend_grid
        return trend_grid.trades_text(TREND_GRIDS[module], TRADES_LIMIT)
    if module in AVG_GRIDS or module in NONSTOPS:
        return avg_trades(module)
    if module in STOCK_GRIDS:
        from breakout import stock_grid
        return stock_grid.trades_text(STOCK_GRIDS[module], TRADES_LIMIT)
    if module in SHORT_GRIDS:
        from breakout import short_grid
        done = [s for s in short_grid.load_state(SHORT_GRIDS[module]).sessions if s.result is not None][-TRADES_LIMIT:]
        rows = [f"  {'✅' if s.result > 0 else '❌'} {s.sym} {_fmt_ts(s.start)} → {s.reason} {100 * s.result:+.1f}% маржи "
                f"${s.margin * s.result:+.2f}" for s in done]
        return f"<b>{module}</b> — закрытые сессии:\n" + ("\n".join(rows) or "  нет")
    if module in REBOUNDS:
        from breakout import rebound
        done = [x for x in rebound.load_state(REBOUNDS[module]).trades if x.real and x.r is not None][-TRADES_LIMIT:]
        rows = [f"  {'✅' if x.r > 0 else '❌'} {x.sym} {_fmt_ts(x.entry_ts)} → {x.reason} {x.r:+.2f}R" for x in done]
        return f"<b>{module}</b> — закрытые DRY-сделки:\n" + ("\n".join(rows) or "  нет")
    if module in LADDERS:
        return ladder_trades(module)
    if module in BASKETS:
        from breakout import basket
        weeks = basket.load_state(BASKETS[module]).history[-29::7]
        return f"<b>{module}</b> — стоимость по неделям:\n" + "\n".join(f"  {d}: ${v:,.2f}" for d, v in weeks)
    rows = journal.load_positions(module, ("closed",), limit=TRADES_LIMIT)
    if not rows:
        return f"<b>{module}</b>: закрытых сделок нет"
    lines = [f"<b>{module}</b> — последние {len(rows)} сделок"]
    for p in rows:
        funding = f" фанд.${p.funding_usd:+.2f}" if p.funding_usd is not None else ""
        lines.append(f"  {_fmt_ts(p.exit_ts)} {SIDE_MARK[p.direction]} {p.symbol} {p.entry:.6g}→{p.exit_price:.6g} "
                     f"({p.exit_reason}) R={p.r_net:+.2f} ${p.pnl_usd:+.2f}{funding}")
    return "\n".join(lines)


REAL_GRID_BUTTONS = ("BREAKOUT_LONG_GRID_KPLUS", "BREAKOUT_AVG_GRID", *NONSTOPS)   # владелец 14.12: K+ — с кнопки, как модули


MODULES_ON_PAGE = 12          # Telegram отклоняет слишком длинное меню — модули отдельно, страницами


def modules_keyboard(page: int) -> list[list[dict]]:
    names = _all_modules()
    pages = (len(names) - 1) // MODULES_ON_PAGE + 1
    page = min(max(page, 0), pages - 1)
    rows = []
    for m in names[page * MODULES_ON_PAGE:(page + 1) * MODULES_ON_PAGE]:
        state = journal.get_state(m)
        short = m.replace("BREAKOUT_", "")
        rows.append([
            {"text": f"{'🟢' if state.enabled else '⏸'} {short}", "callback_data": f"{CALLBACK_PREFIX}toggle|{m}"},
            {"text": f"📜 сделки {short}", "callback_data": f"{CALLBACK_PREFIX}trades|{m}"},
        ])
    near = [(page - 1, "◀️"), (page + 1, "▶️")]
    rows.append([{"text": f"{arrow} стр. {p + 1} из {pages}", "callback_data": f"{CALLBACK_PREFIX}modules|{p}"}
                 for p, arrow in near if 0 <= p < pages])
    rows.append([{"text": "↩️ Меню BREAKOUT", "callback_data": f"{CALLBACK_PREFIX}menu|ALL"}])
    return [r for r in rows if r]


def menu_keyboard() -> list[list[dict]]:
    rows = [[{"text": "📊 Статус всех модулей", "callback_data": f"{CALLBACK_PREFIX}status|ALL"}],
            [{"text": "🧩 Модули: вкл/выкл и сделки", "callback_data": f"{CALLBACK_PREFIX}modules|0"}]]
    rows.append([{"text": "🔔 Уведомления в этот чат", "callback_data": f"{CALLBACK_PREFIX}notify|ALL"}])
    rows.append([{"text": "💰 REAL статус", "callback_data": f"{CALLBACK_PREFIX}realstatus|ALL"},
                 {"text": "💵 Деньги по модулям", "callback_data": f"{CALLBACK_PREFIX}money|ALL"}])
    # REAL-сетки с кнопкой — REAL_GRID_BUTTONS, остальные — командой /breakout real on; включённые — первыми
    names = [(m, "") for m, cfg in MODULES.items() if cfg.real_candidate] + [(m, "сетка ") for m in REAL_GRID_BUTTONS]
    state = {m: journal.get_state(m).real for m, _ in names}
    for m, kind in sorted(names, key=lambda x: not state[x[0]]):
        short = kind + m.replace("BREAKOUT_", "")
        text = f"🟢 на деньгах: {short} → выключить" if state[m] else f"⏸ не на деньгах: {short} → включить"
        rows.append([{"text": text, "callback_data": f"{CALLBACK_PREFIX}{'realoff' if state[m] else 'realask'}|{m}"}])
    return rows


def _real_callback(chat_id: int, action: str, module: str, send: SendFn, send_kb: SendKeyboardFn) -> None:
    """REAL с кнопок: статус, запрос подтверждения, включение, выключение."""
    from breakout.exchange import BybitClient
    if action == "realstatus":
        send(chat_id, real.status_text(BybitClient()))
        return
    if action == "money":
        from breakout import money
        send(chat_id, money.text(BybitClient()))
        return
    from breakout.config import GRID_REAL
    grid = GRID_REAL.get(module) if module in REAL_GRID_BUTTONS else None
    cfg = None if grid else (MODULES.get(module) or LADDERS[module])
    if cfg is not None and not cfg.real_candidate:
        raise ValueError(f"{module} — только наблюдение, REAL не предусмотрен")
    risk_text = (f"сетка: худший случай сессии {100 * grid.budget:.0f}% капитала, до {grid.max_sessions} сессий, риск — в "
                 f"общем лимите счёта" if grid else f"риск {real.risk_text(cfg)} капитала на сделку")
    if module in AVG_GRIDS:
        risk_text = (f"до {grid.max_sessions} ботов по ${AVG_GRIDS[module].deposit:.0f}, стоп бота — потеря всего депозита, "
                     f"сверх общего лимита риска 8%")
    if module in NONSTOPS:
        from breakout import nonstop
        risk_text = nonstop.ask_text(module, grid)
    if action == "realask":
        journal.account_set(f"realask:{module}", str(int(time.time())))   # подтверждение живёт 5 минут
        send_kb(chat_id, f"⚠️ Включить REAL для <b>{module}</b>? Бот начнёт открывать реальные сделки на бирже: "
                         f"{risk_text}; просадка от максимума −{100 * REAL_KILL_DRAWDOWN:.0f}% — "
                         f"входы выключаются, −{100 * REAL_KILL_HARD:.0f}% — закрытие всего.",
                [[{"text": "✅ Да, включить REAL", "callback_data": f"{CALLBACK_PREFIX}realon|{module}"}],
                 [{"text": "Отмена", "callback_data": f"{CALLBACK_PREFIX}menu|ALL"}]])
        return
    if action == "realon":
        asked = int(journal.account_get(f"realask:{module}") or 0)
        journal.account_set(f"realask:{module}", "")
        if time.time() - asked > CONFIRM_TTL_S:      # аудит Qwen: старая кнопка в чате не включает REAL через месяц
            send(chat_id, f"Кнопка подтверждения устарела (> {CONFIRM_TTL_S // 60} мин) — запроси включение {module} заново.")
            return
        send(chat_id, real.enable(module, BybitClient()))
        journal.set_enabled(module, True, chat_id)
    elif action == "realoff":
        journal.set_real(module, False)
        send(chat_id, f"REAL выключен: {module}. Новых входов нет, открытые позиции ведутся до выхода.")
    send_kb(chat_id, MENU_TEXT, menu_keyboard())


def handle_breakout_callback(chat_id: int, data: str, send: SendFn, send_kb: SendKeyboardFn) -> None:
    """data: breakout|<menu|status|trades|toggle|notify|realstatus|realask|realon|realoff>|<МОДУЛЬ|ALL>."""
    parts = data.split("|")
    action = parts[1] if len(parts) > 1 else "menu"
    target = parts[2] if len(parts) > 2 else "ALL"
    denied = access(chat_id, action not in READ_ACTIONS)
    if denied is not None:
        if denied:
            send(chat_id, f"⛔ {denied}")
        return
    if action == "modules":
        send_kb(chat_id, "🧩 Модули BREAKOUT: слева — вкл/выкл, справа — сделки", modules_keyboard(int(target) if target.isdigit() else 0))
        return
    try:
        modules = _resolve_modules(target)
    except ValueError as e:
        send(chat_id, f"⚠️ {e}")
        return
    if action.startswith("real") or action == "money":
        try:
            _real_callback(chat_id, action, modules[0], send, send_kb)
        except Exception as e:
            send(chat_id, f"⚠️ REAL: {e}")
    elif action == "status":
        send_blocks(chat_id, [module_status(m) for m in modules], send)
    elif action == "trades":
        for m in modules:
            send(chat_id, trades_text(m))
    elif action == "toggle":
        for m in modules:
            journal.set_enabled(m, not journal.get_state(m).enabled, chat_id)
        send_kb(chat_id, f"Готово: {', '.join(modules)}", modules_keyboard(_all_modules().index(modules[0]) // MODULES_ON_PAGE))
    elif action == "notify":
        for m in modules:
            journal.set_enabled(m, journal.get_state(m).enabled, chat_id)
        send(chat_id, "🔔 Уведомления BREAKOUT будут приходить в этот чат")
    else:
        send_kb(chat_id, MENU_TEXT, menu_keyboard())


def sides_command(args: list[str], client: "BybitClient") -> str:
    """/breakout real sides [test СИМВОЛ|on|off] [confirm]."""
    from breakout import sides
    what, sure = args[0] if args else "", args[-1:] == ["confirm"]
    if what == "test" and len(args) > 1 and args[1] != "confirm":
        symbol = args[1].upper().replace("USDT", "")
        return real.sides_check(symbol, client) if sure else (
            f"🧪 Проверка откроет на бирже лонг и шорт {symbol} минимальными лотами (~$6 каждый) со стопами 5%, перенесёт стоп шорта, закроет обе "
            f"стороны и сверит факты. Стоит несколько центов комиссий. Запуск: /breakout real sides test {symbol} confirm")
    if what == "off":
        return sides.switch(False, client)
    if what == "on":
        return sides.switch(True, client) if sure else (
            "⚠️ Бот сможет держать лонг и шорт одной монеты вместе (разные модули, на этом же счёте). Две сделки в одну сторону по монете "
            "по-прежнему не открываются. Подтверди: /breakout real sides on confirm")
    return ((sides.status_line().strip() or "лонг и шорт на одной монете: нельзя (не включали)")
            + "\n/breakout real sides test СИМВОЛ confirm — проверка, sides on confirm — включить, sides off — выключить")


def spot_command(args: list[str]) -> str:
    """/breakout real spot [on|off] [confirm]."""
    from breakout import spot_leg
    what, sure = args[0] if args else "", args[-1:] == ["confirm"]
    if what == "off" or what == "on" and sure:
        return spot_leg.switch(what == "on")
    if what == "on":
        return ("⚠️ Новые лонги CRYPTO_4H и золотого креста BTC будут покупаться на споте: до 40% счёта, без фандинга. "
                "Подтверди: /breakout real spot on confirm")
    return spot_leg.status_line().strip() + "\n/breakout real spot on confirm — покупать на споте, spot off — всё на перпе"


def handle_real_command(chat_id: int, args: list[str], send: SendFn) -> None:
    """/breakout real [on|off|reset] [МОДУЛЬ]."""
    from breakout.exchange import BybitClient
    action = args[0].lower() if args else "status"
    client = BybitClient()
    if action == "status":
        send(chat_id, real.status_text(client))
    elif action == "money":
        from breakout import money
        send(chat_id, money.text(client))
    elif action == "reset":
        if len(args) > 1 and args[1].lower() == "confirm":
            send(chat_id, real.reset_kill(client))
        else:
            send(chat_id, "⚠️ Сброс REAL: снимаются автостоп и остановка до сверки, максимум капитала начинается заново "
                          "(просадка до сброса забывается). Подтверди: /breakout real reset confirm")
    elif action == "check" and len(args) > 1:
        symbol = args[1].upper().replace("USDT", "")
        if len(args) > 2 and args[2].lower() == "confirm":
            send(chat_id, real.live_check(symbol, client))
        else:
            send(chat_id, f"🧪 Проверка откроет на бирже лонг {symbol} минимальным лотом (~$6) со стопом −3%, перенесёт стоп, "
                          f"закроет по рынку и сверит факт. Стоит около цента комиссий. Запуск: "
                          f"/breakout real check {symbol} confirm")
    elif action == "resume":
        send(chat_id, real.resume())
    elif action == "drop" and len(args) > 1:
        symbol = args[1].upper().replace("USDT", "")
        if len(args) > 2 and args[2].lower() == "confirm":
            send(chat_id, real.drop_leg(symbol, client))
        else:
            send(chat_id, f"⚠️ Снять из журнала REAL-ногу {symbol}, у которой нет позиции на бирже и не найден факт закрытия? "
                          f"Подтверди: /breakout real drop {symbol} confirm")
    elif action == "avgok" and len(args) > 1:
        from breakout import grid_avg, nonstop
        symbol = args[1].upper().replace("USDT", "")
        owner, name = (nonstop, "нон-стопа") if nonstop.holds(symbol) else (grid_avg, "бота усреднения")
        if len(args) > 2 and args[2].lower() == "confirm":
            send(chat_id, owner.resume(symbol))
        else:
            send(chat_id, f"⚠️ Снять паузу {name} с {symbol} после разбора? Подтверди: "
                          f"/breakout real avgok {symbol} confirm")
    elif action == "spotcheck" and len(args) > 1:
        from breakout import spot_leg
        symbol = args[1].upper().replace("USDT", "")
        if len(args) > 2 and args[2].lower() == "confirm":
            send(chat_id, spot_leg.live_check_spot(symbol, client))
        else:
            send(chat_id, f"🧪 Проверка купит на СПОТЕ {symbol} минимальными лотами (~$12), поставит, перенесёт и снимет стоп, половину "
                          f"продаст по рынку, а вторую биржа должна продать сама по стопу у самой цены. Стоит 2–3 цента. Запуск: "
                          f"/breakout real spotcheck {symbol} confirm")
    elif action == "spot":
        send(chat_id, spot_command([a.lower() for a in args[1:]]))
    elif action == "sides":
        send(chat_id, sides_command([a.lower() for a in args[1:]], client))
    elif action == "closeall":
        if len(args) > 1 and args[1].lower() == "confirm":
            send(chat_id, real.request_close_all())
        else:
            send(chat_id, "⚠️ Закрыть все позиции BREAKOUT (ноги и сетки) по рынку и выключить REAL всех модулей? Подтверди: "
                          "/breakout real closeall confirm")
    elif action == "on" and len(args) > 1 and (len(args) < 3 or args[2].lower() != "confirm"):
        send(chat_id, f"⚠️ Включение REAL для {args[1].upper()}: бот начнёт открывать реальные сделки на бирже. "
                      f"Подтверди: /breakout real on {args[1]} confirm")
    elif action in ("on", "off") and len(args) > 1 and args[1].lower() == "all":
        send(chat_id, "REAL включается и выключается по одному модулю: /breakout real on МОДУЛЬ confirm")
    elif action in ("on", "off") and len(args) > 1:
        for m in _resolve_modules(args[1]):
            if action == "on":
                send(chat_id, real.enable(m, client))
                journal.set_enabled(m, True, chat_id)
            else:
                journal.set_real(m, False)
                send(chat_id, f"REAL выключен: {m}. Новых входов нет, открытые позиции ведутся до выхода.")
    else:
        send(chat_id, "Команды: /breakout real [status|money|on МОДУЛЬ confirm|off МОДУЛЬ|reset|resume|closeall confirm|"
                      "check СИМВОЛ|spotcheck СИМВОЛ|spot on|spot off|sides test СИМВОЛ|sides on|sides off]")


def handle_breakout_command(chat_id: int, args: list[str], send: SendFn) -> None:
    action = args[0].lower() if args else "status"
    target = args[1] if len(args) > 1 else None
    denied = access(chat_id, action not in READ_ACTIONS)
    if denied is not None:
        if denied:
            send(chat_id, f"⛔ {denied}")
        return
    if action == "real":
        try:
            handle_real_command(chat_id, args[1:], send)
        except Exception as e:
            send(chat_id, f"⚠️ REAL: {e}")
        return
    try:
        modules = _resolve_modules(target)
        if action in ("on", "off"):
            for m in modules:
                journal.set_enabled(m, action == "on", chat_id if action == "on" else None)
            send(chat_id, f"BREAKOUT {action}: {', '.join(modules)}")
        elif action == "trades":
            for m in modules:
                send(chat_id, trades_text(m))
        elif action == "status":
            send_blocks(chat_id, [module_status(m) for m in modules], send)
        else:
            send(chat_id, "Команды: /breakout [status|on|off|trades] [stock|stock_55|stock_neutral|stock_dip|stock_young|"
                          "crypto|crypto_4h|rebound_short|rebound_long|young_short|young_short_4h|lag_deep|dca_bull|grid_deep|"
                          "grid_shallow]; "
                          "/breakout real …")
    except ValueError as e:
        send(chat_id, f"⚠️ {e}")
