"""Monitor loop: fill detection, exit attachment, sibling cancel, reconcile.

Runs every MONITOR_INTERVAL seconds and is also what POST /api/sync-trades
triggers on demand. One pass costs one positions call plus one open-orders call
per symbol that has active trades.
"""

from __future__ import annotations

import threading
import time
from decimal import Decimal
from typing import Any

import db
import exchange as ex
from config import MONITOR_INTERVAL, log
from leverage_config import get_leverage

_lock = threading.Lock()

FILLED_STATES = ("Filled", "PartiallyFilledCanceled")
DEAD_STATES = ("Cancelled", "Rejected", "Deactivated", "Untriggered")


class Pass:
    """Per-pass caches so each symbol is queried at most once."""

    def __init__(self) -> None:
        self.positions = ex.positions()
        self.orders: dict[str, dict[str, dict[str, Any]]] = {}
        self.prices: dict[str, Decimal] = {}
        self.pnl: dict[str, dict[str, dict[str, Any]]] = {}
        self.counts = {
            "filled": 0, "closed": 0, "cancelled": 0,
            "updated": 0, "imported": 0, "repaired": 0,
        }

    def open_orders(self, symbol: str) -> dict[str, dict[str, Any]]:
        if symbol not in self.orders:
            self.orders[symbol] = ex.open_orders(symbol)
        return self.orders[symbol]

    def price(self, symbol: str) -> Decimal:
        if symbol not in self.prices:
            self.prices[symbol] = ex.last_price(symbol)
        return self.prices[symbol]

    def closed_pnl(self, symbol: str) -> dict[str, dict[str, Any]]:
        if symbol not in self.pnl:
            self.pnl[symbol] = ex.closed_pnl(symbol)
        return self.pnl[symbol]


# --------------------------------------------------------------------------- #
# Exit orders
# --------------------------------------------------------------------------- #

def _attach_exits(trade: dict[str, Any], qty: Decimal, entry_price: Decimal,
                  state: Pass) -> None:
    """Give the freshly filled trade its own reduce-only TP limit + SL stop."""
    symbol, side = trade["symbol"], trade["side"]
    fields: dict[str, Any] = {
        "status": "open",
        "filled_qty": float(qty),
        "qty": float(qty),
        "entry_price": float(entry_price),
        "filled_at": db.now_iso(),
        "reserved_margin": 0.0,
        "unrealized_pnl": 0.0,
        "error": None,
    }
    problems = []

    try:
        fields["tp_order_id"] = ex.place_tp_limit(
            symbol, side, qty, Decimal(str(trade["tp_price"]))
        )
    except ex.BybitError as exc:
        problems.append(f"TP limit failed: {exc}")

    try:
        fields["sl_order_id"] = ex.place_sl_stop(
            symbol, side, qty, Decimal(str(trade["sl_price"]))
        )
    except ex.BybitError as exc:
        problems.append(f"SL stop failed: {exc}")

    if problems:
        fields["error"] = " | ".join(problems)[:500]
        log.error("Trade %s filled but %s", trade["id"], fields["error"])

    db.update_trade(trade["id"], fields)
    state.counts["filled"] += 1
    state.orders.pop(symbol, None)  # exit orders are new, refresh next pass
    log.info(
        "Trade %s filled: %s %s qty=%s @ %s -> TP %s / SL %s",
        trade["id"], side, symbol, qty, entry_price,
        fields.get("tp_order_id", "MISSING"), fields.get("sl_order_id", "MISSING"),
    )


def _repair_missing_exits(trade: dict[str, Any], state: Pass) -> bool:
    """Re-place an exit leg that was never created or got cancelled.

    Positions imported from Bybit carry no TP/SL levels of the bot's own, so
    they are tracked for PnL only and never given exit orders.
    """
    if trade.get("tp_price") is None or trade.get("sl_price") is None:
        return False

    qty = Decimal(str(trade.get("filled_qty") or trade.get("qty") or 0))
    if qty <= 0:
        return False

    symbol, side = trade["symbol"], trade["side"]
    fields: dict[str, Any] = {}

    if not trade.get("tp_order_id"):
        try:
            fields["tp_order_id"] = ex.place_tp_limit(
                symbol, side, qty, Decimal(str(trade["tp_price"]))
            )
        except ex.BybitError as exc:
            log.error("Trade %s: TP re-place failed: %s", trade["id"], exc)

    if not trade.get("sl_order_id"):
        try:
            fields["sl_order_id"] = ex.place_sl_stop(
                symbol, side, qty, Decimal(str(trade["sl_price"]))
            )
        except ex.BybitError as exc:
            log.error("Trade %s: SL re-place failed: %s", trade["id"], exc)

    if not fields:
        return False
    fields["error"] = None
    db.update_trade(trade["id"], fields)
    state.counts["repaired"] += 1
    state.orders.pop(symbol, None)
    log.info("Trade %s: re-placed missing exit order(s) %s", trade["id"], list(fields))
    return True


def _close(trade: dict[str, Any], reason: str, state: Pass,
           sibling: str | None = None, exit_order_id: str | None = None) -> None:
    """Cancel the sibling exit order and close the local record."""
    symbol = trade["symbol"]
    if sibling and trade.get(sibling):
        ex.cancel(symbol, trade[sibling])

    fields: dict[str, Any] = {
        "status": "closed",
        "close_reason": reason,
        "unrealized_pnl": 0.0,
        "reserved_margin": 0.0,
    }

    record = None
    if exit_order_id:
        record = state.closed_pnl(symbol).get(exit_order_id)
    if record:
        fields["realized_pnl"] = float(ex.to_decimal(record.get("closedPnl")))
        exit_price = ex.to_decimal(record.get("avgExitPrice"))
        if exit_price > 0:
            fields["exit_price"] = float(exit_price)

    db.update_trade(trade["id"], fields)
    state.counts["closed"] += 1
    state.orders.pop(symbol, None)
    log.info(
        "Trade %s closed (%s) pnl=%s",
        trade["id"], reason, fields.get("realized_pnl", "unknown"),
    )


# --------------------------------------------------------------------------- #
# Pending entries
# --------------------------------------------------------------------------- #

def _target_hit_before_fill(trade: dict[str, Any], state: Pass) -> bool:
    """Mirror the Pine script's "Cancelled (Target Hit)" behaviour.

    The script only performs this check while it is flat, so the bot only
    performs it while the symbol has no open position. Once trades are stacked,
    a resting entry survives until it fills or a new signal supersedes it.
    """
    symbol, side = trade["symbol"], trade["side"]
    if any(key[0] == symbol for key in state.positions):
        return False

    try:
        price = state.price(symbol)
    except ex.BybitError:
        return False

    tp = Decimal(str(trade["tp_price"]))
    return price >= tp if side == "Buy" else price <= tp


def _handle_pending(trade: dict[str, Any], state: Pass) -> None:
    symbol = trade["symbol"]
    order_id = trade.get("entry_order_id")
    if not order_id:
        return

    order = state.open_orders(symbol).get(order_id)

    if order is not None:
        filled = ex.to_decimal(order.get("cumExecQty"))
        if filled > 0:
            # Partially filled and still resting: protect what we have and drop
            # the remainder so the trade keeps a single matching exit pair.
            ex.cancel(symbol, order_id)
            avg = ex.to_decimal(order.get("avgPrice")) or Decimal(str(trade["limit_price"]))
            _attach_exits(trade, filled, avg, state)
            return

        if _target_hit_before_fill(trade, state):
            ex.cancel(symbol, order_id)
            db.update_trade(trade["id"], {
                "status": "cancelled",
                "close_reason": "target_hit_before_fill",
                "reserved_margin": 0.0,
            })
            state.counts["cancelled"] += 1
            log.info("Trade %s cancelled: TP reached before the entry filled",
                     trade["id"])
        return

    # Not live any more: resolve what happened to it.
    final = ex.order_state(symbol, order_id)
    status = final.get("orderStatus", "")
    filled = ex.to_decimal(final.get("cumExecQty"))

    if filled > 0:
        avg = ex.to_decimal(final.get("avgPrice")) or Decimal(str(trade["limit_price"]))
        _attach_exits(trade, filled, avg, state)
    elif status in DEAD_STATES:
        db.update_trade(trade["id"], {
            "status": "cancelled",
            "close_reason": f"entry_{status.lower()}",
            "reserved_margin": 0.0,
        })
        state.counts["cancelled"] += 1
    elif status:
        log.info("Trade %s: entry order in state %s, waiting", trade["id"], status)


# --------------------------------------------------------------------------- #
# Open trades
# --------------------------------------------------------------------------- #

def _handle_open(trade: dict[str, Any], state: Pass) -> None:
    symbol, side = trade["symbol"], trade["side"]
    position = state.positions.get((symbol, side))

    if position is None:
        # Position gone entirely: cancel whatever is left and reconcile.
        pnl = state.closed_pnl(symbol)
        exit_id = next(
            (oid for oid in (trade.get("tp_order_id"), trade.get("sl_order_id"))
             if oid and oid in pnl),
            None,
        )
        reason = "closed"
        if exit_id and exit_id == trade.get("tp_order_id"):
            reason = "take_profit"
        elif exit_id and exit_id == trade.get("sl_order_id"):
            reason = "stop_loss"

        for key in ("tp_order_id", "sl_order_id"):
            if trade.get(key) and trade[key] in state.open_orders(symbol):
                ex.cancel(symbol, trade[key])
        _close(trade, reason, state, exit_order_id=exit_id)
        return

    if not trade.get("tp_order_id") or not trade.get("sl_order_id"):
        if _repair_missing_exits(trade, state):
            return

    orders = state.open_orders(symbol)
    tp_id, sl_id = trade.get("tp_order_id"), trade.get("sl_order_id")

    if tp_id and tp_id not in orders:
        final = ex.order_state(symbol, tp_id)
        if ex.to_decimal(final.get("cumExecQty")) > 0:
            _close(trade, "take_profit", state, sibling="sl_order_id",
                   exit_order_id=tp_id)
            return
        if final.get("orderStatus", "") in DEAD_STATES:
            log.warning("Trade %s: TP order vanished (%s), re-placing",
                        trade["id"], final.get("orderStatus"))
            db.update_trade(trade["id"], {"tp_order_id": None})
            return

    if sl_id and sl_id not in orders:
        final = ex.order_state(symbol, sl_id)
        if ex.to_decimal(final.get("cumExecQty")) > 0:
            _close(trade, "stop_loss", state, sibling="tp_order_id",
                   exit_order_id=sl_id)
            return
        if final.get("orderStatus", "") in DEAD_STATES:
            log.warning("Trade %s: SL order vanished (%s), re-placing",
                        trade["id"], final.get("orderStatus"))
            db.update_trade(trade["id"], {"sl_order_id": None})
            return

    # Still live: per-trade unrealized PnL from this trade's own entry price.
    mark = ex.to_decimal(position.get("markPrice"))
    entry = ex.to_decimal(trade.get("entry_price"))
    qty = ex.to_decimal(trade.get("filled_qty") or trade.get("qty"))
    if mark > 0 and entry > 0 and qty > 0:
        direction = Decimal(1) if side == "Buy" else Decimal(-1)
        db.update_trade(trade["id"], {
            "unrealized_pnl": float((mark - entry) * qty * direction),
        })
        state.counts["updated"] += 1


def _import_unknown(state: Pass) -> None:
    for (symbol, side), position in state.positions.items():
        if db.open_trades_for(symbol, side):
            continue
        tp_raw = position.get("takeProfit") or ""
        sl_raw = position.get("stopLoss") or ""
        db.insert_trade({
            "symbol": symbol,
            "side": side,
            "status": "open",
            "source": "bybit",
            "entry_price": float(ex.to_decimal(position.get("avgPrice"))),
            "qty": float(ex.to_decimal(position.get("size"))),
            "filled_qty": float(ex.to_decimal(position.get("size"))),
            "leverage": int(ex.to_decimal(position.get("leverage")) or get_leverage(symbol)),
            "tp_price": float(tp_raw) if tp_raw not in ("", "0") else None,
            "sl_price": float(sl_raw) if sl_raw not in ("", "0") else None,
            "unrealized_pnl": float(ex.to_decimal(position.get("unrealisedPnl"))),
        })
        state.counts["imported"] += 1
        log.info("Imported untracked %s %s position from Bybit", side, symbol)


# --------------------------------------------------------------------------- #
# Entry points
# --------------------------------------------------------------------------- #

def run_once() -> dict[str, int]:
    with _lock:
        state = Pass()

        # One bad record must never abort the pass: other trades in this pass
        # may be waiting for a fill or an exit to be reconciled.
        for trade in db.trades_with_status("pending"):
            try:
                _handle_pending(trade, state)
            except Exception:
                log.exception("Trade %s (pending) monitor error", trade["id"])

        for trade in db.trades_with_status("open"):
            try:
                _handle_open(trade, state)
            except Exception:
                log.exception("Trade %s (open) monitor error", trade["id"])

        try:
            _import_unknown(state)
        except Exception:
            log.exception("Import of untracked positions failed")

        return state.counts


def loop() -> None:
    log.info("Monitor started (every %ss)", MONITOR_INTERVAL)
    while True:
        time.sleep(MONITOR_INTERVAL)
        try:
            counts = run_once()
            if any(counts.values()):
                log.info("Monitor: %s", {k: v for k, v in counts.items() if v})
        except Exception as exc:
            log.error("Monitor pass failed: %s", exc)


def start() -> None:
    threading.Thread(target=loop, name="monitor", daemon=True).start()
