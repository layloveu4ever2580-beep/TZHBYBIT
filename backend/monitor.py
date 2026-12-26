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
import sizing_check as sc
from config import MARGIN_UTILISATION, MONITOR_INTERVAL, log
from leverage_config import get_leverage

_lock = threading.Lock()

FILLED_STATES = ("Filled", "PartiallyFilledCanceled")
DEAD_STATES = ("Cancelled", "Rejected", "Deactivated", "Untriggered")
TERMINAL_STATES = FILLED_STATES + DEAD_STATES


class Pass:
    """Per-pass caches so each symbol is queried at most once."""

    def __init__(self) -> None:
        self.positions = ex.positions()
        self.orders: dict[str, dict[str, dict[str, Any]]] = {}
        self.prices: dict[str, Decimal] = {}
        self.pnl: dict[str, dict[str, dict[str, Any]]] = {}
        self.exits_checked: set[int] = set()  # check 4 ran in this pass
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

def _check_filled(trade: dict[str, Any], qty: Decimal, allow_topup: bool = True) -> Decimal | None:
    """Entry check 3: the filled quantity against what the target profit needs.

    Returns the quantity still to buy when the fill is short and a top-up is
    possible, otherwise None. While the entry order is still working,
    ``allow_topup`` is False: the remaining fills are tracked instead.
    """
    try:
        target = Decimal(str(trade.get("target_profit") or 0))
        if target <= 0 or not trade.get("limit_price") or not trade.get("tp_price"):
            sc.record(trade["id"], 3, "unverified", actual=qty,
                      detail="trade has no target profit or signal prices")
            return None
        limit = Decimal(str(trade["limit_price"]))
        expected = sc.required_qty(
            trade["symbol"], limit, Decimal(str(trade["tp_price"])), target
        )
    except (ex.BybitError, ArithmeticError) as exc:
        sc.record(trade["id"], 3, "unverified", actual=qty, detail=str(exc))
        return None

    if qty >= expected:
        sc.record(trade["id"], 3, "pass", expected=expected, actual=qty,
                  detail="" if qty == expected else "filled more than expected")
        return None

    if not allow_topup:
        sc.record(trade["id"], 3, "tracking", expected=expected, actual=qty,
                  detail="entry order still working; exits follow each fill")
        return None

    topup, reason = sc.topup_plan(trade["symbol"], limit, expected - qty)
    if topup is None:
        log.error("Trade %s filled %s of %s and cannot be topped up: %s",
                  trade["id"], qty, expected, reason)
        sc.record(trade["id"], 3, "uncorrectable", expected=expected, actual=qty,
                  detail=reason)
    return topup


def _place_topup(trade: dict[str, Any], qty: Decimal) -> None:
    """Buy the missing quantity with a limit order at the trade's own limit.

    The existing exit legs are amended to the new total when it fills; no new
    TP or SL order is created, so the conditional-order cap is unaffected.
    """
    symbol, side = trade["symbol"], trade["side"]
    limit = Decimal(str(trade["limit_price"]))
    held = Decimal(str(trade.get("filled_qty") or trade.get("qty") or 0))
    expected = held + qty
    try:
        leverage = Decimal(trade.get("leverage") or 1)
        free = ex.available_balance() - Decimal(str(db.reserved_margin_total()))
        required = qty * limit / leverage
        if free <= 0 or required > free * Decimal(str(MARGIN_UTILISATION)):
            raise ex.BybitError(
                f"not enough free margin for the top-up: need {required:.2f}, "
                f"{free:.2f} uncommitted"
            )
        order_id = ex.place_limit_entry(symbol, side, qty, limit)
    except ex.BybitError as exc:
        log.error("Trade %s: top-up of %s failed: %s", trade["id"], qty, exc)
        sc.record(trade["id"], 3, "uncorrectable", expected=expected, actual=held,
                  detail=f"top-up of {qty} not placed: {exc}")
        return
    db.update_trade(trade["id"], {"topup_order_id": order_id, "topup_qty": float(qty)})
    sc.record(trade["id"], 3, "corrected", expected=expected, actual=held,
              detail=f"top-up {qty} placed as order {order_id}; exits follow on fill")
    log.info("Trade %s: topping up %s (order %s)", trade["id"], qty, order_id)


def _compare_legs(trade: dict[str, Any], qty: Decimal,
                  orders: dict[str, dict[str, Any]] | None = None) -> tuple[str, str]:
    """Read both exit legs back from Bybit and amend any that differ from the
    position quantity and the signal's TP and SL prices."""
    symbol = trade["symbol"]
    legs = {"tp": trade.get("tp_order_id"), "sl": trade.get("sl_order_id")}
    prices = {
        "tp": Decimal(str(trade["tp_price"])),
        "sl": Decimal(str(trade["sl_price"])),
    }
    try:
        if orders is None:
            orders = ex.open_orders(symbol)
        wrong, missing = sc.leg_problems(symbol, qty, orders, legs, prices)
        if wrong:
            for leg, order_id, _got in wrong:
                if leg == "tp":
                    ex.amend_order(symbol, order_id, qty=qty, price=prices["tp"])
                else:
                    ex.amend_order(symbol, order_id, qty=qty, trigger_price=prices["sl"])
            names = ", ".join(f"{leg} qty {got}" for leg, _oid, got in wrong)
            wrong_after, _ = sc.leg_problems(
                symbol, qty, ex.open_orders(symbol), legs, prices
            )
            if wrong_after:
                return "fail", f"legs still differ after amending ({names}, want {qty})"
            return "corrected", f"amended {names} to {qty}"
    except ex.BybitError as exc:
        return "unverified", str(exc)
    if missing:
        return "unverified", f"not found among live orders: {', '.join(missing)}"
    return "pass", ""


def _cancel_confirmed(symbol: str, order_id: str) -> bool:
    """Cancel an order and confirm on Bybit that it is no longer resting."""
    for _ in range(3):
        ex.cancel(symbol, order_id)
        try:
            if order_id not in ex.open_orders(symbol):
                return True
        except ex.BybitError as exc:
            log.warning("Could not confirm cancel of %s on %s: %s", order_id, symbol, exc)
    return False


def _check_exits(trade: dict[str, Any], qty: Decimal, state: Pass) -> None:
    """Entry check 4: TP and SL legs as they rest on Bybit."""
    result, detail = _compare_legs(trade, qty)
    if result == "fail":
        log.error("Trade %s: entry check 4 failed: %s", trade["id"], detail)
    sc.record(trade["id"], 4, result, expected=qty, detail=detail)
    state.exits_checked.add(trade["id"])


def _check_open(trade: dict[str, Any], state: Pass) -> None:
    """Entry check 5: the live position and both legs while the trade is open."""
    symbol, side = trade["symbol"], trade["side"]
    qty = Decimal(str(trade.get("filled_qty") or trade.get("qty") or 0))
    problems = []
    position = state.positions.get((symbol, side))
    size = ex.to_decimal(position.get("size")) if position else Decimal(0)
    if size < qty:
        problems.append(f"Bybit position {size} is smaller than the trade's {qty}")
    if trade.get("target_profit") and trade.get("entry_price") and trade.get("tp_price"):
        try:
            sc.check_open_profit(
                symbol, qty, Decimal(str(trade["entry_price"])),
                Decimal(str(trade["tp_price"])), Decimal(str(trade["target_profit"])),
            )
        except (sc.SizingCheckError, ex.BybitError) as exc:
            problems.append(str(exc))
    result, detail = _compare_legs(trade, qty)
    if problems:
        result, detail = "fail", "; ".join([*problems, detail] if detail else problems)
    if result == "fail":
        log.error("Trade %s: entry check 5 failed: %s", trade["id"], detail)
    sc.record(trade["id"], 5, result, expected=qty, actual=size, detail=detail)


def _settle_topup(trade: dict[str, Any], state: Pass) -> bool:
    """Fold a filled top-up into the trade: amend both legs to the new total.

    Returns True when the top-up was resolved on this pass.
    """
    symbol, order_id = trade["symbol"], trade["topup_order_id"]
    order = state.open_orders(symbol).get(order_id)
    if order is not None:
        filled = ex.to_decimal(order.get("cumExecQty"))
        if filled <= 0:
            return False
        if not _cancel_confirmed(symbol, order_id):
            log.warning("Trade %s: top-up cancel not confirmed; retrying", trade["id"])
            return False
        final = ex.order_state(symbol, order_id)
        if not final:
            return False
        filled = ex.to_decimal(final.get("cumExecQty"))
        avg = ex.to_decimal(final.get("avgPrice"))
        status = final.get("orderStatus", "")
    else:
        final = ex.order_state(symbol, order_id)
        filled = ex.to_decimal(final.get("cumExecQty"))
        avg = ex.to_decimal(final.get("avgPrice"))
        status = final.get("orderStatus", "")
        if not final:
            return False

    held = Decimal(str(trade.get("filled_qty") or trade.get("qty") or 0))
    fields: dict[str, Any] = {"topup_order_id": None, "topup_qty": None}
    if filled <= 0:
        db.update_trade(trade["id"], fields)
        sc.record(trade["id"], 3, "uncorrectable", actual=held,
                  detail=f"top-up order ended {status} without filling")
        return True

    total = held + filled
    old_entry = ex.to_decimal(trade.get("entry_price"))
    if avg > 0 and old_entry > 0:
        fields["entry_price"] = float((old_entry * held + avg * filled) / total)
    fields.update({"filled_qty": float(total), "qty": float(total)})
    db.update_trade(trade["id"], fields)
    trade = {**trade, **fields}
    result, detail = _compare_legs(trade, total)
    sc.record(trade["id"], 3, "corrected", actual=total,
              detail=f"top-up filled {filled}, position now {total}; legs {result}")
    # Re-run checks 4 and 5 against the new total.
    db.clear_check(trade["id"], 4)
    db.clear_check(trade["id"], 5)
    sc.record(trade["id"], 4, result, expected=total, detail=detail)
    state.exits_checked.add(trade["id"])
    state.orders.pop(symbol, None)
    log.info("Trade %s: top-up filled, position %s -> %s", trade["id"], held, total)
    # A top-up can partial-fill too. Keep going until the target size is
    # reached instead of leaving the position short.
    shortfall = _check_filled(trade, total)
    if shortfall:
        _place_topup(trade, shortfall)
    return True


def _attach_exits(trade: dict[str, Any], qty: Decimal, entry_price: Decimal,
                  state: Pass, allow_topup: bool = True) -> None:
    """Give the freshly filled trade its own reduce-only TP limit + SL stop.

    A partially filled entry that is still working passes ``allow_topup=False``:
    its remaining fills are tracked and the same legs are amended, rather than
    cancelling the entry and placing a second order.
    """
    symbol, side = trade["symbol"], trade["side"]
    shortfall = _check_filled(trade, qty, allow_topup=allow_topup)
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

    # Entry check 4 reads the new exit legs back; the top-up (if the fill was
    # short) goes out last so the filled quantity is already protected.
    trade = {**trade, **fields}
    if trade.get("tp_order_id") and trade.get("sl_order_id"):
        _check_exits(trade, qty, state)
    if shortfall:
        _place_topup(trade, shortfall)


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


def _filled_qty(trade: dict[str, Any]) -> Decimal:
    value = trade.get("filled_qty")
    return Decimal(str(value if value is not None else trade.get("qty") or 0))


def _sync_fill(trade: dict[str, Any], qty: Decimal, entry_price: Decimal,
               state: Pass) -> None:
    """Record a cumulative entry fill and move both exit legs to that quantity."""
    symbol = trade["symbol"]
    fields: dict[str, Any] = {
        "status": "open",
        "filled_qty": float(qty),
        "qty": float(qty),
        "entry_price": float(entry_price),
        "reserved_margin": 0.0,
        "error": None,
    }
    if not trade.get("filled_at"):
        fields["filled_at"] = db.now_iso()
    db.update_trade(trade["id"], fields)
    updated = {**trade, **fields}

    _check_filled(updated, qty, allow_topup=False)
    if _repair_missing_exits(updated, state):
        updated = db.get_trade(trade["id"]) or updated
    result, detail = _compare_legs(updated, qty)
    if result == "fail":
        log.error("Trade %s: exit sync failed: %s", trade["id"], detail)
    sc.record(trade["id"], 4, result, expected=qty, detail=detail)
    db.clear_check(trade["id"], 5)
    state.exits_checked.add(trade["id"])
    state.orders.pop(symbol, None)
    log.info(
        "Trade %s: entry fill is now %s @ %s; TP/SL qty %s",
        trade["id"], qty, entry_price, qty,
    )


def _sync_entry_order(trade: dict[str, Any], state: Pass) -> None:
    """Follow a still-working entry order through every partial fill.

    The entry order is left on the book. Each pass reads its cumulative fill
    and amends the TP/SL legs to match, so a 50,000 order filled in five pieces
    ends with 50,000 of protection rather than just the first piece.
    """
    order_id = trade.get("entry_order_id")
    if not order_id:
        return
    symbol = trade["symbol"]
    order = state.open_orders(symbol).get(order_id)
    if order is not None:
        filled = ex.to_decimal(order.get("cumExecQty"))
        if filled > _filled_qty(trade):
            avg = ex.to_decimal(order.get("avgPrice"))
            if avg <= 0:
                avg = ex.to_decimal(trade.get("entry_price")) or Decimal(str(trade["limit_price"]))
            _sync_fill(trade, filled, avg, state)
        return

    final = ex.order_state(symbol, order_id)
    if not final:
        return
    status = final.get("orderStatus", "")
    filled = ex.to_decimal(final.get("cumExecQty"))
    if filled > _filled_qty(trade):
        avg = ex.to_decimal(final.get("avgPrice"))
        if avg <= 0:
            avg = ex.to_decimal(trade.get("entry_price")) or Decimal(str(trade["limit_price"]))
        _sync_fill(trade, filled, avg, state)

    if status in TERMINAL_STATES:
        db.update_trade(trade["id"], {"entry_order_id": None})
        # A cancelled/rejected entry that still has a remainder gets the
        # top-up path. A fully filled entry needs nothing more.
        if filled > 0 and (status in DEAD_STATES or status == "PartiallyFilledCanceled"):
            updated = db.get_trade(trade["id"]) or trade
            if not updated.get("topup_order_id"):
                shortfall = _check_filled(updated, filled, allow_topup=True)
                if shortfall:
                    _place_topup(updated, shortfall)


def _close(trade: dict[str, Any], reason: str, state: Pass,
           sibling: str | None = None, exit_order_id: str | None = None) -> None:
    """Cancel the sibling exit order and close the local record."""
    symbol = trade["symbol"]
    if trade.get("entry_order_id"):
        if not _cancel_confirmed(symbol, trade["entry_order_id"]):
            problem = f"entry order {trade['entry_order_id']} may still be live"
            log.critical("Trade %s: %s", trade["id"], problem)
            for key in ("tp_order_id", "sl_order_id", "topup_order_id"):
                if trade.get(key):
                    ex.cancel(symbol, trade[key])
            db.update_trade(trade["id"], {"error": problem[:500]})
            return
    if sibling and trade.get(sibling):
        ex.cancel(symbol, trade[sibling])
    if trade.get("topup_order_id"):
        ex.cancel(symbol, trade["topup_order_id"])

    fields: dict[str, Any] = {
        "entry_order_id": None,
        "topup_order_id": None,
        "topup_qty": None,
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
            # Keep the entry working. Cancelling here loses the rest of the
            # order and leaves TP/SL stuck on the first partial fill.
            avg = ex.to_decimal(order.get("avgPrice")) or Decimal(str(trade["limit_price"]))
            _attach_exits(trade, filled, avg, state, allow_topup=False)
            return

        if _target_hit_before_fill(trade, state):
            if _cancel_confirmed(symbol, order_id):
                final = ex.order_state(symbol, order_id)
                filled = ex.to_decimal(final.get("cumExecQty"))
                if filled > 0:
                    avg = ex.to_decimal(final.get("avgPrice")) or Decimal(str(trade["limit_price"]))
                    _attach_exits(trade, filled, avg, state, allow_topup=False)
                    db.update_trade(trade["id"], {"entry_order_id": None})
                    log.info(
                        "Trade %s filled %s before the cancel; exits attached",
                        trade["id"], filled,
                    )
                else:
                    db.update_trade(trade["id"], {
                        "status": "cancelled",
                        "close_reason": "target_hit_before_fill",
                        "reserved_margin": 0.0,
                    })
                    state.counts["cancelled"] += 1
                    log.info("Trade %s cancelled: TP reached before the entry filled",
                             trade["id"])
            else:
                log.warning("Trade %s: entry cancel not confirmed; retrying",
                            trade["id"])
        return

    # Not live any more: resolve what happened to it.
    final = ex.order_state(symbol, order_id)
    status = final.get("orderStatus", "")
    filled = ex.to_decimal(final.get("cumExecQty"))

    if filled > 0:
        avg = ex.to_decimal(final.get("avgPrice")) or Decimal(str(trade["limit_price"]))
        _attach_exits(trade, filled, avg, state,
                      allow_topup=status in TERMINAL_STATES)
        if status in TERMINAL_STATES:
            db.update_trade(trade["id"], {"entry_order_id": None})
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
    _sync_entry_order(trade, state)
    trade = db.get_trade(trade["id"]) or trade
    position = state.positions.get((symbol, side))
    if position is None:
        # A fill can land just after the pass's position snapshot. Refresh once
        # before treating the trade as closed, so a fresh fill is not lost.
        state.positions = ex.positions()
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

    if trade.get("topup_order_id") and _settle_topup(trade, state):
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

    # Entry checks 4 and 5 for trades whose exits were attached or repaired
    # earlier; check 5 waits for a pass after check 4.
    if tp_id and sl_id and trade["id"] not in state.exits_checked:
        if not db.has_check(trade["id"], 4):
            _check_exits(trade, ex.to_decimal(trade.get("filled_qty") or trade.get("qty")), state)
        elif not db.has_check(trade["id"], 5):
            _check_open(trade, state)

    # Every pass, make sure both legs still cover the cumulative fill. This
    # catches a missed amend or a leg changed outside the bot.
    if tp_id and sl_id and trade["id"] not in state.exits_checked:
        qty = _filled_qty(trade)
        if qty > 0:
            result, detail = _compare_legs(trade, qty, state.open_orders(symbol))
            if result != "pass":
                latest = db.latest_checks([trade["id"]]).get(trade["id"], [])
                last = next((c for c in latest if c["number"] == 4), None)
                if not last or last["result"] != result or last["expected"] != str(qty):
                    sc.record(trade["id"], 4, result, expected=qty, detail=detail)
                if result == "fail":
                    log.error("Trade %s: exit check failed: %s", trade["id"], detail)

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
