"""Five-point check that a trade's size matches the target profit.

The limit, TP and SL prices come from the signal; the bot derives the quantity
from them so that ``qty * |tp - limit|`` equals the target profit. One trade is
verified at five stages of its life, and every result is stored in the
``trade_checks`` table (``GET /api/trades/<id>/checks``):

1. ``pre_placement``  the sized quantity re-derived from the formula, before
                      anything is sent to Bybit
2. ``order_accepted`` the resting limit order read back from Bybit
3. ``filled``         the filled quantity against the quantity the target needs
4. ``exits_attached`` the TP and SL legs read back from Bybit
5. ``open``           the live position and both legs while the trade is open

Where the exchange holds less than the target needs, the executor and monitor
correct it (amend the resting order, or follow cumulative partial fills and
amend the exit legs) instead of rejecting the trade. A quantity raised to the
exchange minimum makes the profit exceed the target; that is tolerated, not an
error.
"""

from __future__ import annotations

from decimal import ROUND_DOWN, Decimal
from typing import Any

import db
import exchange as ex

CHECKS = 5

STAGES = {
    1: "pre_placement",
    2: "order_accepted",
    3: "filled",
    4: "exits_attached",
    5: "open",
}


class SizingCheckError(RuntimeError):
    """A sizing check failed; the message names the check and the numbers."""


def _fail(number: int, message: str) -> None:
    raise SizingCheckError(
        f"entry check {number}/{CHECKS} ({STAGES[number]}) failed: {message}"
    )


def record(
    trade_id: int, number: int, result: str,
    expected: Any = None, actual: Any = None, detail: str = "",
) -> None:
    """Store one check result. ``result`` is pass, tracking, fail, corrected,
    unverified or uncorrectable."""
    db.record_check(trade_id, number, STAGES[number], result, expected, actual, detail)


# --------------------------------------------------------------------------- #
# Check 1: before placement
# --------------------------------------------------------------------------- #

def check_inputs(
    number: int,
    entry: Decimal,
    tp: Decimal,
    target_profit: Decimal,
    stored: dict[str, Any],
    current_target: Decimal,
) -> None:
    """Prices and target used for sizing equal what is stored and configured."""
    if Decimal(str(stored["limit_price"])) != entry or Decimal(str(stored["tp_price"])) != tp:
        _fail(number, "limit/TP used for sizing differ from the stored signal")
    if current_target != target_profit:
        _fail(number, f"target profit changed during sizing ({target_profit} vs {current_target})")
    if entry <= 0 or target_profit <= 0 or tp == entry:
        _fail(number, f"invalid inputs limit={entry} tp={tp} target={target_profit}")


def check_recompute(
    number: int, symbol: str, entry: Decimal, tp: Decimal,
    target_profit: Decimal, qty: Decimal, sizing: dict[str, Any],
) -> None:
    """Independent derivation of qty from the formula, without ``size_position``."""
    info = ex.instrument(symbol)
    qty_floor = (target_profit / abs(tp - entry) / info["qty_step"]).to_integral_value(
        rounding=ROUND_DOWN
    ) * info["qty_step"]
    if sizing["bumped_to"] is None:
        if qty != qty_floor:
            _fail(number, f"qty {qty} but formula gives {qty_floor}")
    elif qty < qty_floor and sizing["bumped_to"] != "max_qty":
        _fail(number, f"qty {qty} is below the formula value {qty_floor}")


def check_profit(
    number: int, symbol: str, entry: Decimal, tp: Decimal,
    target_profit: Decimal, qty: Decimal, sizing: dict[str, Any],
) -> None:
    """Profit at TP is the target, within one lot step, or above it when the
    exchange minimum forced the size up (which is tolerated, not an error)."""
    info = ex.instrument(symbol)
    distance = abs(tp - entry)
    profit = qty * distance
    tolerance = info["qty_step"] * distance
    bumped = sizing["bumped_to"]
    if bumped in ("min_qty", "min_notional"):
        if profit < target_profit:
            _fail(number, f"profit {profit} below target {target_profit} after {bumped} raise")
    elif bumped == "max_qty":
        if profit > target_profit:
            _fail(number, f"profit {profit} above target {target_profit} at max qty")
        if profit <= target_profit - tolerance:
            _fail(
                number,
                f"exchange max qty {qty} yields {profit} at TP, below target {target_profit}",
            )
    elif profit > target_profit or profit <= target_profit - tolerance:
        _fail(number, f"profit at TP {profit} is not the target {target_profit} (lot step {info['qty_step']})")


def order_payload(symbol: str, qty: Decimal, entry: Decimal) -> tuple[str, str]:
    """The qty and price strings ``place_limit_entry`` will send."""
    info = ex.instrument(symbol)
    return (
        ex.fmt(qty, info["qty_step"]),
        ex.fmt(ex.quantize(entry, info["tick_size"]), info["tick_size"]),
    )


def check_payload(
    number: int, symbol: str, entry: Decimal, qty: Decimal,
) -> None:
    """The formatted order parameters still carry the intended qty and limit."""
    info = ex.instrument(symbol)
    qty_text, price_text = order_payload(symbol, qty, entry)
    if Decimal(qty_text) != qty:
        _fail(number, f"order qty {qty_text} differs from sized qty {qty}")
    if abs(Decimal(price_text) - entry) > info["tick_size"] / 2:
        _fail(number, f"order price {price_text} differs from limit {entry} by more than half a tick")


def check_presubmit(
    symbol: str, entry: Decimal, tp: Decimal, target_profit: Decimal,
    qty: Decimal, sizing: dict[str, Any], stored: dict[str, Any],
    current_target: Decimal,
) -> None:
    """Check 1: everything that can be verified before the order is sent."""
    check_inputs(1, entry, tp, target_profit, stored, current_target)
    check_recompute(1, symbol, entry, tp, target_profit, qty, sizing)
    check_profit(1, symbol, entry, tp, target_profit, qty, sizing)
    check_payload(1, symbol, entry, qty)


# --------------------------------------------------------------------------- #
# Check 2: the resting entry order on Bybit
# --------------------------------------------------------------------------- #

def check_resting_order(
    number: int, symbol: str, order_id: str, entry: Decimal, qty: Decimal,
) -> bool:
    """Fetch the order back from Bybit and compare qty and price.

    Returns False when the order could not be found (not verified); raises
    ``SizingCheckError`` on a mismatch.
    """
    info = ex.instrument(symbol)
    order = ex.open_orders(symbol).get(order_id) or ex.order_state(symbol, order_id)
    if not order:
        return False
    got_qty = ex.to_decimal(order.get("qty"))
    got_price = ex.to_decimal(order.get("price"))
    if got_qty != qty:
        _fail(number, f"Bybit holds qty {got_qty}, expected {qty}")
    if abs(got_price - entry) > info["tick_size"] / 2:
        _fail(number, f"Bybit holds price {got_price}, expected {entry}")
    return True


# --------------------------------------------------------------------------- #
# Check 3: after the fill
# --------------------------------------------------------------------------- #

def required_qty(
    symbol: str, entry: Decimal, tp: Decimal, target_profit: Decimal,
) -> Decimal:
    """Quantity the target profit needs, including exchange minimums."""
    return ex.size_position(symbol, entry, tp, target_profit)[0]


def topup_plan(symbol: str, entry: Decimal, shortfall: Decimal) -> tuple[Decimal | None, str]:
    """Quantity that can be added for a shortfall, or None and why not.

    The top-up is never raised to an exchange minimum: that would overshoot the
    target profit, so a shortfall below the minimum is left uncorrected.
    """
    info = ex.instrument(symbol)
    qty = ex.quantize(shortfall, info["qty_step"], ROUND_DOWN)
    if qty <= 0:
        return None, "shortfall is below one lot step"
    if qty < info["min_qty"]:
        return None, f"shortfall {qty} is below the minimum order qty {info['min_qty']}"
    if qty * entry < info["min_notional"]:
        return None, f"shortfall notional {qty * entry} is below the minimum {info['min_notional']}"
    return qty, ""


# --------------------------------------------------------------------------- #
# Checks 4 and 5: exit legs and the live position
# --------------------------------------------------------------------------- #

def leg_problems(
    symbol: str, qty: Decimal, orders: dict[str, dict[str, Any]],
    legs: dict[str, str | None], prices: dict[str, Decimal],
) -> tuple[list[tuple[str, str, Decimal]], list[str]]:
    """Compare each exit leg on Bybit with the position quantity and price.

    ``legs`` maps a leg name (tp, sl) to its order id and ``prices`` to the
    intended TP limit or SL trigger price. Returns the legs whose quantity or
    price differs as ``(leg, order_id, got_qty)`` and the legs that could not be
    found among the live orders.
    """
    info = ex.instrument(symbol)
    wrong: list[tuple[str, str, Decimal]] = []
    missing: list[str] = []
    for leg, order_id in legs.items():
        order = orders.get(order_id) if order_id else None
        if order is None:
            missing.append(leg)
            continue
        got_qty = ex.to_decimal(order.get("qty"))
        field = "price" if leg == "tp" else "triggerPrice"
        got_price = ex.to_decimal(order.get(field))
        price_ok = abs(got_price - prices[leg]) <= info["tick_size"] / 2
        if got_qty != qty or not price_ok:
            wrong.append((leg, order_id or "", got_qty))
    return wrong, missing


def check_open_profit(
    symbol: str, qty: Decimal, entry_price: Decimal, tp: Decimal,
    target_profit: Decimal,
) -> None:
    """Profit at TP for the position actually held (check 5)."""
    info = ex.instrument(symbol)
    distance = abs(tp - entry_price)
    profit = qty * distance
    if profit <= target_profit - info["qty_step"] * distance:
        _fail(5, f"position {qty} yields {profit} at TP, below target {target_profit}")
