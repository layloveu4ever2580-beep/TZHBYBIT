"""SQLite persistence for trades and settings.

Trade lifecycle
---------------
queued     accepted from the webhook, waiting for an executor thread
pending    limit entry resting on the exchange
open       entry has fills, reduce-only TP limit + SL stop track the cumulative fill
closed     TP or SL filled (or the position disappeared)
cancelled  resting entry cancelled before it ever filled
failed     rejected by validation, sizing, margin check or Bybit
"""

from __future__ import annotations

import os
import sqlite3
import threading
from contextlib import closing
from datetime import datetime, timezone
from typing import Any

from config import DB_PATH, DEFAULT_TARGET_PROFIT, MAX_CONCURRENT_PER_SYMBOL
from leverage_config import DEFAULT_LEVERAGE, LEVERAGE_CONFIG

_lock = threading.Lock()

ACTIVE_STATUSES = ("queued", "pending", "open")

SCHEMA = """
CREATE TABLE IF NOT EXISTS trades (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    signal_id        TEXT UNIQUE,
    created_at       TEXT NOT NULL,
    updated_at       TEXT NOT NULL,
    symbol           TEXT NOT NULL,
    side             TEXT NOT NULL,
    status           TEXT NOT NULL,
    source           TEXT NOT NULL DEFAULT 'webhook',

    limit_price      REAL,
    tp_price         REAL,
    sl_price         REAL,
    target_profit    REAL,
    leverage         INTEGER,
    qty              REAL,
    reserved_margin  REAL,

    entry_order_id   TEXT,
    entry_price      REAL,
    filled_qty       REAL,
    filled_at        TEXT,

    tp_order_id      TEXT,
    sl_order_id      TEXT,
    topup_order_id   TEXT,
    topup_qty        REAL,

    exit_price       REAL,
    realized_pnl     REAL,
    unrealized_pnl   REAL,
    close_reason     TEXT,
    error            TEXT,
    payload          TEXT
);

CREATE INDEX IF NOT EXISTS idx_trades_status ON trades (status);
CREATE INDEX IF NOT EXISTS idx_trades_symbol ON trades (symbol, side, status);

CREATE TABLE IF NOT EXISTS trade_checks (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    trade_id   INTEGER NOT NULL,
    number     INTEGER NOT NULL,
    stage      TEXT NOT NULL,
    result     TEXT NOT NULL,
    expected   TEXT,
    actual     TEXT,
    detail     TEXT,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_checks_trade ON trade_checks (trade_id, number);

CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS symbols (
    symbol       TEXT PRIMARY KEY,
    leverage     INTEGER NOT NULL,
    max_leverage INTEGER,
    enabled      INTEGER NOT NULL DEFAULT 1,
    added_at     TEXT NOT NULL,
    updated_at   TEXT NOT NULL
);
"""

DEFAULT_SETTINGS = {
    "target_profit": str(DEFAULT_TARGET_PROFIT),
    "trading_enabled": "true",
    "max_concurrent_per_symbol": str(MAX_CONCURRENT_PER_SYMBOL),
    "allow_opposite_direction": "false",
}


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _connect() -> sqlite3.Connection:
    directory = os.path.dirname(DB_PATH)
    if directory:
        os.makedirs(directory, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


def init_db() -> None:
    with _lock, closing(_connect()) as conn:
        conn.executescript(SCHEMA)
        # Databases created before the top-up columns existed.
        columns = {r["name"] for r in conn.execute("PRAGMA table_info(trades)")}
        for column, kind in (("topup_order_id", "TEXT"), ("topup_qty", "REAL")):
            if column not in columns:
                conn.execute(f"ALTER TABLE trades ADD COLUMN {column} {kind}")
        for key, value in DEFAULT_SETTINGS.items():
            conn.execute(
                "INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)",
                (key, value),
            )
        # Seed the pair list from leverage_config.py on first run so an existing
        # deployment keeps trading the symbols it already knew about.
        stamp = now_iso()
        for symbol, leverage in LEVERAGE_CONFIG.items():
            conn.execute(
                "INSERT OR IGNORE INTO symbols "
                "(symbol, leverage, enabled, added_at, updated_at) "
                "VALUES (?, ?, 1, ?, ?)",
                (symbol.upper(), int(leverage), stamp, stamp),
            )
        conn.commit()


# --------------------------------------------------------------------------- #
# Settings
# --------------------------------------------------------------------------- #

SETTING_KEYS = tuple(DEFAULT_SETTINGS)


def get_settings() -> dict[str, Any]:
    with _lock, closing(_connect()) as conn:
        rows = conn.execute("SELECT key, value FROM settings").fetchall()
    raw = {r["key"]: r["value"] for r in rows}
    return {
        "target_profit": float(raw.get("target_profit", DEFAULT_TARGET_PROFIT)),
        "trading_enabled": raw.get("trading_enabled", "true") == "true",
        "max_concurrent_per_symbol": int(
            raw.get("max_concurrent_per_symbol", MAX_CONCURRENT_PER_SYMBOL)
        ),
        "allow_opposite_direction": raw.get("allow_opposite_direction") == "true",
        "default_leverage": DEFAULT_LEVERAGE,
    }


def save_settings(updates: dict[str, Any]) -> dict[str, Any]:
    with _lock, closing(_connect()) as conn:
        for key, value in updates.items():
            if key not in SETTING_KEYS:
                continue
            if isinstance(value, bool):
                value = "true" if value else "false"
            conn.execute(
                "INSERT INTO settings (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, str(value)),
            )
        conn.commit()
    return get_settings()


# --------------------------------------------------------------------------- #
# Trades
# --------------------------------------------------------------------------- #

def insert_trade(fields: dict[str, Any]) -> int:
    fields = dict(fields)
    fields.setdefault("created_at", now_iso())
    fields.setdefault("updated_at", now_iso())
    columns = ", ".join(fields)
    placeholders = ", ".join("?" for _ in fields)
    with _lock, closing(_connect()) as conn:
        cur = conn.execute(
            f"INSERT INTO trades ({columns}) VALUES ({placeholders})",
            tuple(fields.values()),
        )
        conn.commit()
        return int(cur.lastrowid)


def update_trade(trade_id: int, fields: dict[str, Any]) -> None:
    if not fields:
        return
    fields = dict(fields)
    fields["updated_at"] = now_iso()
    assignments = ", ".join(f"{k} = ?" for k in fields)
    with _lock, closing(_connect()) as conn:
        conn.execute(
            f"UPDATE trades SET {assignments} WHERE id = ?",
            (*fields.values(), trade_id),
        )
        conn.commit()


def _query(sql: str, params: tuple = ()) -> list[dict[str, Any]]:
    with _lock, closing(_connect()) as conn:
        return [dict(r) for r in conn.execute(sql, params).fetchall()]


def get_trade(trade_id: int) -> dict[str, Any] | None:
    rows = _query("SELECT * FROM trades WHERE id = ?", (trade_id,))
    return rows[0] if rows else None


def get_by_signal_id(signal_id: str) -> dict[str, Any] | None:
    rows = _query("SELECT * FROM trades WHERE signal_id = ?", (signal_id,))
    return rows[0] if rows else None


def list_trades(limit: int = 500) -> list[dict[str, Any]]:
    return _query("SELECT * FROM trades ORDER BY id DESC LIMIT ?", (limit,))


def trades_with_status(*statuses: str) -> list[dict[str, Any]]:
    marks = ", ".join("?" for _ in statuses)
    return _query(
        f"SELECT * FROM trades WHERE status IN ({marks}) ORDER BY id ASC", statuses
    )


def pending_entries(symbol: str, side: str) -> list[dict[str, Any]]:
    return _query(
        "SELECT * FROM trades WHERE symbol = ? AND side = ? AND status = 'pending' "
        "ORDER BY id ASC",
        (symbol, side),
    )


def count_open(symbol: str) -> int:
    rows = _query(
        "SELECT COUNT(*) AS n FROM trades WHERE symbol = ? AND status = 'open'",
        (symbol,),
    )
    return int(rows[0]["n"])


def active_sides(symbol: str) -> set[str]:
    rows = _query(
        "SELECT DISTINCT side FROM trades WHERE symbol = ? "
        "AND status IN ('pending', 'open')",
        (symbol,),
    )
    return {r["side"] for r in rows}


def open_trades_for(symbol: str, side: str | None = None) -> list[dict[str, Any]]:
    if side:
        return _query(
            "SELECT * FROM trades WHERE symbol = ? AND side = ? AND status = 'open' "
            "ORDER BY id ASC",
            (symbol, side),
        )
    return _query(
        "SELECT * FROM trades WHERE symbol = ? AND status = 'open' ORDER BY id ASC",
        (symbol,),
    )


def reserved_margin_total() -> float:
    """Margin already committed by resting entries that have not filled yet."""
    rows = _query(
        "SELECT COALESCE(SUM(reserved_margin), 0) AS total FROM trades "
        "WHERE status IN ('queued', 'pending')"
    )
    return float(rows[0]["total"] or 0.0)


def requeue_orphans() -> list[int]:
    """After a restart, anything left 'queued' never reached an executor."""
    rows = _query("SELECT id FROM trades WHERE status = 'queued' ORDER BY id ASC")
    return [r["id"] for r in rows]


# --------------------------------------------------------------------------- #
# Trading pairs
# --------------------------------------------------------------------------- #

def list_symbols() -> list[dict[str, Any]]:
    return _query("SELECT * FROM symbols ORDER BY symbol ASC")


def get_symbol(symbol: str) -> dict[str, Any] | None:
    rows = _query("SELECT * FROM symbols WHERE symbol = ?", (symbol.upper(),))
    return rows[0] if rows else None


def upsert_symbol(
    symbol: str, leverage: int, max_leverage: int | None = None,
    enabled: bool = True,
) -> dict[str, Any]:
    symbol = symbol.upper()
    stamp = now_iso()
    with _lock, closing(_connect()) as conn:
        conn.execute(
            "INSERT INTO symbols (symbol, leverage, max_leverage, enabled, "
            "added_at, updated_at) VALUES (?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(symbol) DO UPDATE SET "
            "leverage = excluded.leverage, "
            "max_leverage = excluded.max_leverage, "
            "enabled = excluded.enabled, "
            "updated_at = excluded.updated_at",
            (symbol, int(leverage), max_leverage, 1 if enabled else 0, stamp, stamp),
        )
        conn.commit()
    return get_symbol(symbol)  # type: ignore[return-value]


def delete_symbol(symbol: str) -> bool:
    with _lock, closing(_connect()) as conn:
        cur = conn.execute("DELETE FROM symbols WHERE symbol = ?", (symbol.upper(),))
        conn.commit()
        return cur.rowcount > 0


def resolve_leverage(symbol: str) -> int:
    """Leverage for a symbol: the pair list wins, then leverage_config.py."""
    row = get_symbol(symbol)
    if row:
        return int(row["leverage"])
    return int(LEVERAGE_CONFIG.get(symbol.upper(), DEFAULT_LEVERAGE))


def active_trade_count(symbol: str) -> int:
    marks = ", ".join("?" for _ in ACTIVE_STATUSES)
    rows = _query(
        f"SELECT COUNT(*) AS n FROM trades WHERE symbol = ? "
        f"AND status IN ({marks})",
        (symbol.upper(), *ACTIVE_STATUSES),
    )
    return int(rows[0]["n"])


# --------------------------------------------------------------------------- #
# Entry sizing checks (see sizing_check.py)
# --------------------------------------------------------------------------- #

def record_check(
    trade_id: int, number: int, stage: str, result: str,
    expected: Any = None, actual: Any = None, detail: str = "",
) -> None:
    with _lock, closing(_connect()) as conn:
        conn.execute(
            "INSERT INTO trade_checks (trade_id, number, stage, result, expected, "
            "actual, detail, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                trade_id, number, stage, result,
                None if expected is None else str(expected),
                None if actual is None else str(actual),
                detail[:500], now_iso(),
            ),
        )
        conn.commit()


def list_checks(trade_id: int) -> list[dict[str, Any]]:
    return _query(
        "SELECT * FROM trade_checks WHERE trade_id = ? ORDER BY id ASC", (trade_id,)
    )


def latest_checks(trade_ids: list[int]) -> dict[int, list[dict[str, Any]]]:
    """Newest result per check number, for each of the given trades."""
    if not trade_ids:
        return {}
    found: dict[int, dict[int, dict[str, Any]]] = {}
    marks = ", ".join("?" for _ in trade_ids)
    for row in _query(
        f"SELECT * FROM trade_checks WHERE trade_id IN ({marks}) ORDER BY id ASC",
        tuple(trade_ids),
    ):
        found.setdefault(row["trade_id"], {})[row["number"]] = row
    return {tid: [per[n] for n in sorted(per)] for tid, per in found.items()}


def has_check(trade_id: int, number: int) -> bool:
    rows = _query(
        "SELECT 1 FROM trade_checks WHERE trade_id = ? AND number = ? LIMIT 1",
        (trade_id, number),
    )
    return bool(rows)


def clear_check(trade_id: int, number: int) -> None:
    """Forget a check so it runs again (after a top-up changes the position)."""
    with _lock, closing(_connect()) as conn:
        conn.execute(
            "DELETE FROM trade_checks WHERE trade_id = ? AND number = ?",
            (trade_id, number),
        )
        conn.commit()
