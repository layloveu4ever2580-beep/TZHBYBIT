"""Five-point check that a trade's entry sizing matches the target profit.

The limit, TP and SL prices come from the signal; the bot derives the quantity
from them so that ``qty * |tp - limit|`` equals the target profit. These checks
re-derive and compare that at five points of one trade, and the executor
rejects the trade if any of them fails.
"""

from __future__ import annotations

from decimal import ROUND_DOWN, Decimal
from typing import Any

import exchange as ex

CHECKS = 5


class SizingCheckError(RuntimeError):
    """A sizing check failed; the message names the check and the numbers."""


def _fail(number: int, message: str) -> None:
    raise SizingCheckError(f"entry check {number}/{CHECKS} failed: {message}")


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
