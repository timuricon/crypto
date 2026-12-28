"""Журнал BREAKOUT: journal_breakout.db (SQLite, WAL). Только этот модуль ходит в БД."""
from __future__ import annotations

import json
import sqlite3
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, fields

from breakout.config import (AVG_GRIDS, BASKETS, DB_PATH, LADDERS, LONG_GRIDS, MODULES, NONSTOPS, PROVALS, PUMPS, REBOUNDS, SHORT_GRIDS,
                             STOCK_GRIDS, STOCK_XSECS, TREND_GRIDS)
from breakout.engine import Position
from breakout.ladder import LadderRow

_SCHEMA = """
CREATE TABLE IF NOT EXISTS positions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    module TEXT NOT NULL, symbol TEXT NOT NULL, direction TEXT NOT NULL,
    status TEXT NOT NULL, signal_ts INTEGER NOT NULL, atr_signal REAL, mom REAL,
    entry_ts INTEGER, entry REAL, stop_init REAL, stop REAL, risk REAL,
    qty REAL, risk_cash REAL, be_done INTEGER DEFAULT 0, last_bar_ts INTEGER,
    exit_ts INTEGER, exit_price REAL, exit_reason TEXT, pnl_usd REAL, r_net REAL,
    ext_price_signal REAL, updated_at REAL
);
CREATE INDEX IF NOT EXISTS idx_pos_module_status ON positions(module, status);
CREATE TABLE IF NOT EXISTS module_state (
    module TEXT PRIMARY KEY, enabled INTEGER NOT NULL, balance REAL NOT NULL, chat_id INTEGER,
    last_regime TEXT, last_run REAL, last_error TEXT
);
CREATE TABLE IF NOT EXISTS real_account (
    key TEXT PRIMARY KEY, value TEXT
);
CREATE TABLE IF NOT EXISTS signal_cursor (
    module TEXT NOT NULL, symbol TEXT NOT NULL, last_ts INTEGER NOT NULL,
    PRIMARY KEY (module, symbol)
);
CREATE TABLE IF NOT EXISTS ladders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    module TEXT NOT NULL, symbol TEXT NOT NULL, kind TEXT NOT NULL, status TEXT NOT NULL,
    signal_ts INTEGER NOT NULL, deposit REAL NOT NULL, start_ts INTEGER, last_bar_ts INTEGER, end_ts INTEGER,
    state TEXT, pnl_usd REAL, reason TEXT, fills INTEGER, rank INTEGER, btc_state TEXT, note TEXT, updated_at REAL
);
CREATE INDEX IF NOT EXISTS idx_ladder_module_status ON ladders(module, status);
CREATE TABLE IF NOT EXISTS ladder_bans (
    module TEXT NOT NULL, symbol TEXT NOT NULL, ts INTEGER NOT NULL,
    PRIMARY KEY (module, symbol)
);
"""

_POS_COLS = [f.name for f in fields(Position) if f.name != "id"]


@dataclass
class ModuleState:
    module: str
    enabled: bool
    balance: float
    chat_id: int | None
    last_regime: str | None
    last_run: float | None
    last_error: str | None
    real: bool = False


@contextmanager
def _db() -> Iterator[sqlite3.Connection]:
    """Соединение на одну операцию: commit при успехе, закрытие всегда."""
    con = sqlite3.connect(DB_PATH, timeout=10, check_same_thread=False)
    con.row_factory = sqlite3.Row
    try:
        con.execute("PRAGMA journal_mode=WAL")
        yield con
        con.commit()
    finally:
        con.close()


def _sql_type(annotation: str) -> str:
    return "TEXT" if "str" in annotation else "INTEGER" if ("int" in annotation or "bool" in annotation) else "REAL"


def _migrate(con: sqlite3.Connection) -> None:
    """Добавить колонки, появившиеся после создания БД (без потери данных)."""
    have = {r[1] for r in con.execute("PRAGMA table_info(positions)")}
    for f in fields(Position):
        if f.name != "id" and f.name not in have:
            con.execute(f"ALTER TABLE positions ADD COLUMN {f.name} {_sql_type(str(f.type))}")
    if "real" not in {r[1] for r in con.execute("PRAGMA table_info(module_state)")}:
        con.execute("ALTER TABLE module_state ADD COLUMN real INTEGER NOT NULL DEFAULT 0")


def init_db() -> None:
    with _db() as con:
        con.executescript(_SCHEMA)
        _migrate(con)
        for name, cfg in [*MODULES.items(), *LADDERS.items(), *BASKETS.items(), *REBOUNDS.items(), *SHORT_GRIDS.items(),
                          *LONG_GRIDS.items(), *TREND_GRIDS.items(), *PROVALS.items(), *STOCK_XSECS.items(),
                          *PUMPS.items(), *STOCK_GRIDS.items(), *AVG_GRIDS.items(), *NONSTOPS.items()]:
            con.execute("INSERT OR IGNORE INTO module_state(module, enabled, balance, chat_id) "
                        "VALUES (?, 1, ?, NULL)", (name, cfg.start_balance))


def get_state(module: str) -> ModuleState:
    with _db() as con:
        row = con.execute("SELECT enabled, balance, chat_id, last_regime, last_run, last_error, real "
                          "FROM module_state WHERE module=?", (module,)).fetchone()
    if row is None:
        raise RuntimeError(f"модуль {module} не инициализирован в {DB_PATH}")
    return ModuleState(module, bool(row[0]), float(row[1]), row[2], row[3], row[4], row[5], bool(row[6]))


def record_run(module: str, regime: str | None, error: str | None) -> None:
    with _db() as con:
        con.execute("UPDATE module_state SET last_regime=?, last_run=?, last_error=? WHERE module=?",
                    (regime, time.time(), error, module))


def set_enabled(module: str, enabled: bool, chat_id: int | None) -> None:
    with _db() as con:
        con.execute("UPDATE module_state SET enabled=?, chat_id=COALESCE(?, chat_id) WHERE module=?",
                    (int(enabled), chat_id, module))


def add_balance(module: str, delta: float) -> None:
    with _db() as con:
        con.execute("UPDATE module_state SET balance = balance + ? WHERE module=?", (delta, module))


def save_position(pos: Position) -> None:
    with _db() as con:
        _write_position(con, pos)


def close_position(pos: Position, balance_delta: float) -> None:
    """Закрытая сделка и баланс модуля — одной транзакцией (аудит Qwen 25.11: сбой между ними удваивал зачисление)."""
    with _db() as con:
        _write_position(con, pos)
        con.execute("UPDATE module_state SET balance = balance + ? WHERE module=?", (balance_delta, pos.module))


def _write_position(con: sqlite3.Connection, pos: Position) -> None:
    values = [getattr(pos, c) for c in _POS_COLS]
    values[_POS_COLS.index("be_done")] = int(pos.be_done)
    if pos.id is None:
        cur = con.execute(
            f"INSERT INTO positions({', '.join(_POS_COLS)}, updated_at) "
            f"VALUES ({', '.join('?' * len(_POS_COLS))}, ?)", values + [time.time()])
        pos.id = cur.lastrowid
    else:
        sets = ", ".join(f"{c}=?" for c in _POS_COLS)
        con.execute(f"UPDATE positions SET {sets}, updated_at=? WHERE id=?", values + [time.time(), pos.id])


def _row_to_position(row: sqlite3.Row) -> Position:
    data = {c: row[c] for c in _POS_COLS}
    data["be_done"] = bool(data["be_done"])
    return Position(id=row["id"], **data)


def load_positions(module: str, statuses: tuple[str, ...], limit: int | None = None) -> list[Position]:
    marks = ", ".join("?" * len(statuses))
    sql = (f"SELECT * FROM positions WHERE module=? AND status IN ({marks}) "
           f"ORDER BY COALESCE(exit_ts, entry_ts, signal_ts) DESC")
    if limit:
        sql += f" LIMIT {int(limit)}"
    with _db() as con:
        return [_row_to_position(r) for r in con.execute(sql, (module, *statuses))]


def get_cursor(module: str, symbol: str) -> int | None:
    with _db() as con:
        row = con.execute("SELECT last_ts FROM signal_cursor WHERE module=? AND symbol=?",
                          (module, symbol)).fetchone()
    return row[0] if row else None


def set_cursor(module: str, symbol: str, ts: int) -> None:
    with _db() as con:
        con.execute("INSERT INTO signal_cursor(module, symbol, last_ts) VALUES (?, ?, ?) "
                    "ON CONFLICT(module, symbol) DO UPDATE SET last_ts=MAX(last_ts, excluded.last_ts)",
                    (module, symbol, ts))


# ───────────────────────── REAL ─────────────────────────

def set_real(module: str, on: bool) -> None:
    with _db() as con:
        con.execute("UPDATE module_state SET real=? WHERE module=?", (int(on), module))


def load_real(module: str, statuses: tuple[str, ...]) -> list[Position]:
    """Сделки модуля с REAL-ногой в заданных статусах."""
    marks = ", ".join("?" * len(statuses))
    with _db() as con:
        rows = con.execute(f"SELECT * FROM positions WHERE module=? AND real_status IN ({marks}) ORDER BY id",
                           (module, *statuses)).fetchall()
    return [_row_to_position(r) for r in rows]


def load_by_id(pos_id: int | None) -> Position | None:
    if pos_id is None:
        return None
    with _db() as con:
        row = con.execute("SELECT * FROM positions WHERE id=?", (pos_id,)).fetchone()
    return _row_to_position(row) if row else None


def account_get(key: str) -> str | None:
    with _db() as con:
        row = con.execute("SELECT value FROM real_account WHERE key=?", (key,)).fetchone()
    return row[0] if row and row[0] not in (None, "") else None


def account_set(key: str, value: str) -> None:
    account_set_many({key: value})


def account_set_many(values: dict[str, str]) -> None:
    """Несколько ключей счёта одной транзакцией (индекс NAV: сбой посередине не оставит смесь старого и нового)."""
    with _db() as con:
        con.executemany("INSERT INTO real_account(key, value) VALUES (?, ?) "
                        "ON CONFLICT(key) DO UPDATE SET value=excluded.value", list(values.items()))


# ───────────────────────── модули с докупками (breakout/ladder.py) ─────────────────────────

_LADDER_COLS = [f.name for f in fields(LadderRow) if f.name != "id"]


def _ladder_values(row: LadderRow) -> list:
    return [json.dumps(row.state, ensure_ascii=False) if c == "state" else getattr(row, c) for c in _LADDER_COLS]


def _write_ladder(con: sqlite3.Connection, row: LadderRow) -> None:
    values = _ladder_values(row) + [time.time()]
    if row.id is None:
        cur = con.execute(f"INSERT INTO ladders({', '.join(_LADDER_COLS)}, updated_at) "
                          f"VALUES ({', '.join('?' * len(_LADDER_COLS))}, ?)", values)
        row.id = cur.lastrowid
    else:
        sets = ", ".join(f"{c}=?" for c in _LADDER_COLS)
        con.execute(f"UPDATE ladders SET {sets}, updated_at=? WHERE id=?", values + [row.id])


def save_ladder(row: LadderRow) -> None:
    with _db() as con:
        _write_ladder(con, row)


def close_ladder(row: LadderRow, balance_delta: float) -> None:
    """Итог цикла / сессии и баланс модуля — одной транзакцией (повтор после сбоя не удвоит баланс)."""
    with _db() as con:
        _write_ladder(con, row)
        con.execute("UPDATE module_state SET balance = balance + ? WHERE module=?", (balance_delta, row.module))


def load_ladders(module: str, statuses: tuple[str, ...], limit: int | None = None) -> list[LadderRow]:
    marks = ", ".join("?" * len(statuses))
    sql = (f"SELECT * FROM ladders WHERE module=? AND status IN ({marks}) "
           f"ORDER BY COALESCE(end_ts, start_ts, signal_ts) DESC, id DESC")
    if limit:
        sql += f" LIMIT {int(limit)}"
    with _db() as con:
        rows = con.execute(sql, (module, *statuses)).fetchall()
    out = []
    for r in rows:
        data = {c: r[c] for c in _LADDER_COLS}
        data["state"] = json.loads(data["state"]) if data["state"] else {}
        out.append(LadderRow(id=r["id"], **data))
    return out


def ban_ladder_symbol(module: str, symbol: str, ts: int) -> None:
    with _db() as con:
        con.execute("INSERT OR IGNORE INTO ladder_bans(module, symbol, ts) VALUES (?, ?, ?)", (module, symbol, ts))


def ladder_banned(module: str) -> set[str]:
    with _db() as con:
        return {r[0] for r in con.execute("SELECT symbol FROM ladder_bans WHERE module=?", (module,))}
