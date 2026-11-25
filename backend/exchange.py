"""Bybit V5 access: retrying transport, instrument metadata, sizing, orders."""

from __future__ import annotations

import threading
import time
from decimal import ROUND_DOWN, ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any

from pybit.unified_trading import HTTP

from config import API_KEY, API_SECRET, CATEGORY, SETTLE_COIN, TESTNET, log

RATE_LIMIT_CODES = {10006, 10018, 10429}
RATE_LIMIT_HINTS = ("rate limit", "too many visits", "too many requests")

_session: HTTP | None = None
_session_lock = threading.Lock()


class BybitError(RuntimeError):
    """Bybit rejected a request."""


def session() -> HTTP:
    global _session
    with _session_lock:
        if _session is None:
            if not API_KEY or not API_SECRET:
                raise BybitError("BYBIT_API_KEY / BYBIT_API_SECRET are not configured")
            _session = HTTP(
                testnet=TESTNET,
                api_key=API_KEY,
                api_secret=API_SECRET,
                recv_window=10_000,
            )
        return _session


def _rate_limited(exc: Exception) -> bool:
    text = str(exc).lower()
    if any(hint in text for hint in RATE_LIMIT_HINTS):
        return True
    return getattr(exc, "status_code", None) in RATE_LIMIT_CODES


def call(method: str, /, _retries: int = 4, **kwargs: Any) -> dict[str, Any]:
    """Invoke a pybit method, retrying with exponential backoff on rate limits."""
    delay = 0.5
    last: Exception | None = None

    for attempt in range(_retries):
        try:
            response = getattr(session(), method)(**kwargs)
        except Exception as exc:
            last = exc
            if _rate_limited(exc) and attempt < _retries - 1:
                log.warning(
                    "Rate limited on %s (%d/%d), retrying in %.1fs",
                    method, attempt + 1, _retries, delay,
                )
                time.sleep(delay)
                delay *= 2
                continue
            raise BybitError(f"{method} failed: {exc}") from exc

        code = response.get("retCode", 0)
        if code == 0:
            return response
        if code in RATE_LIMIT_CODES and attempt < _retries - 1:
            time.sleep(delay)
            delay *= 2
            continue
        raise BybitError(f"{method} failed [{code}]: {response.get('retMsg', '?')}")

    raise BybitError(f"{method} failed after {_retries} attempts: {last}")


# --------------------------------------------------------------------------- #
# Instruments and prices
# --------------------------------------------------------------------------- #

_instruments: dict[str, dict[str, Any]] = {}
_leverage_cache: dict[str, int] = {}


def normalize_symbol(ticker: str) -> str:
    symbol = (ticker or "").strip().upper()
    for suffix in (".P", "PERP"):
        if symbol.endswith(suffix):
            symbol = symbol[: -len(suffix)]
    return symbol.replace(".", "")


def instrument(symbol: str) -> dict[str, Any]:
    cached = _instruments.get(symbol)
    if cached:
        return cached

    items = call("get_instruments_info", category=CATEGORY, symbol=symbol) \
        .get("result", {}).get("list", [])
    if not items:
        raise BybitError(f"Unknown symbol {symbol} on Bybit {CATEGORY}")

    raw = items[0]
    lot = raw.get("lotSizeFilter", {})
    price_filter = raw.get("priceFilter", {})
    info = {
        "symbol": raw["symbol"],
        "contract_type": raw.get("contractType", ""),
        "settle_coin": raw.get("settleCoin", ""),
        "trading_status": raw.get("status", ""),
        "qty_step": Decimal(str(lot.get("qtyStep", "0.001"))),
        "min_qty": Decimal(str(lot.get("minOrderQty", "0"))),
        "max_qty": Decimal(str(lot.get("maxOrderQty", "0") or "0")),
        "min_notional": Decimal(str(lot.get("minNotionalValue", "5") or "5")),
        "tick_size": Decimal(str(price_filter.get("tickSize", "0.01"))),
        "max_leverage": Decimal(
            str(raw.get("leverageFilter", {}).get("maxLeverage", "10"))
        ),
    }
    _instruments[symbol] = info
    return info


def quantize(value: Decimal, step: Decimal, rounding: str = ROUND_HALF_UP) -> Decimal:
    if step <= 0:
        return value
    return (value / step).quantize(Decimal(1), rounding=rounding) * step


def fmt(value: Decimal, step: Decimal) -> str:
    decimals = max(-step.as_tuple().exponent, 0)
    return f"{value:.{decimals}f}"


def to_decimal(value: Any, default: str = "0") -> Decimal:
    try:
        return Decimal(str(value if value not in (None, "") else default))
    except InvalidOperation:
        return Decimal(default)


def last_price(symbol: str) -> Decimal:
    items = call("get_tickers", category=CATEGORY, symbol=symbol) \
        .get("result", {}).get("list", [])
    if not items:
        raise BybitError(f"No ticker data for {symbol}")
    return to_decimal(items[0].get("lastPrice"))


def available_balance() -> Decimal:
    accounts = call("get_wallet_balance", accountType="UNIFIED") \
        .get("result", {}).get("list", [])
    if not accounts:
        return Decimal("0")
    account = accounts[0]
    for field in ("totalAvailableBalance", "totalMarginBalance"):
        if account.get(field) not in (None, ""):
            return to_decimal(account[field])
    for coin in account.get("coin", []):
        if coin.get("coin") == SETTLE_COIN:
            return to_decimal(
                coin.get("availableToWithdraw") or coin.get("walletBalance")
            )
    return Decimal("0")


def apply_leverage(symbol: str, leverage: int) -> int:
    """Set leverage for a symbol, clamped to the instrument maximum."""
    target = max(int(min(Decimal(leverage), instrument(symbol)["max_leverage"])), 1)
    if _leverage_cache.get(symbol) == target:
        return target
    try:
        call(
            "set_leverage",
            category=CATEGORY,
            symbol=symbol,
            buyLeverage=str(target),
            sellLeverage=str(target),
        )
    except BybitError as exc:
        # 110043: leverage not modified.
        if "110043" not in str(exc) and "not modified" not in str(exc).lower():
            raise
    _leverage_cache[symbol] = target
    return target


# --------------------------------------------------------------------------- #
# Sizing
# --------------------------------------------------------------------------- #

def size_position(
    symbol: str, entry_price: Decimal, tp_price: Decimal, target_profit: Decimal
) -> tuple[Decimal, dict[str, Any]]:
    """Quantity that yields ``target_profit`` when TP fills.

    Uses the limit entry price rather than the live price, because that is where
    the trade will actually be filled.
    """
    info = instrument(symbol)
    distance = abs(tp_price - entry_price)
    if distance <= 0:
        raise BybitError("take profit equals the entry price, cannot size position")

    raw = target_profit / distance
    qty = quantize(raw, info["qty_step"], ROUND_DOWN)
    bumped = None

    if qty < info["min_qty"]:
        qty, bumped = info["min_qty"], "min_qty"
    if info["max_qty"] > 0 and qty > info["max_qty"]:
        qty, bumped = info["max_qty"], "max_qty"

    if qty * entry_price < info["min_notional"]:
        qty = quantize(
            info["min_notional"] / entry_price + info["qty_step"],
            info["qty_step"],
            ROUND_HALF_UP,
        )
        bumped = "min_notional"

    return qty, {
        "raw_qty": str(raw),
        "qty_step": str(info["qty_step"]),
        "tp_distance": str(distance),
        "notional": str(qty * entry_price),
        "expected_profit": str(qty * distance),
        "bumped_to": bumped,
    }


# --------------------------------------------------------------------------- #
# Orders
# --------------------------------------------------------------------------- #

def opposite(side: str) -> str:
    return "Sell" if side == "Buy" else "Buy"


def sanitize_link_id(value: str) -> str:
    allowed = [c for c in value if c.isalnum() or c in "-_"]
    return "".join(allowed)[:36]


def place_limit_entry(
    symbol: str, side: str, qty: Decimal, price: Decimal, link_id: str = ""
) -> str:
    info = instrument(symbol)
    params: dict[str, Any] = {
        "category": CATEGORY,
        "symbol": symbol,
        "side": side,
        "orderType": "Limit",
        "qty": fmt(qty, info["qty_step"]),
        "price": fmt(quantize(price, info["tick_size"]), info["tick_size"]),
        "timeInForce": "GTC",
        "reduceOnly": False,
        "positionIdx": 0,
    }
    if link_id:
        params["orderLinkId"] = sanitize_link_id(link_id)
    return call("place_order", **params)["result"]["orderId"]


def place_tp_limit(symbol: str, side: str, qty: Decimal, price: Decimal) -> str:
    """Reduce-only limit order so the TP fills at exactly the requested price."""
    info = instrument(symbol)
    return call(
        "place_order",
        category=CATEGORY,
        symbol=symbol,
        side=opposite(side),
        orderType="Limit",
        qty=fmt(qty, info["qty_step"]),
        price=fmt(quantize(price, info["tick_size"]), info["tick_size"]),
        timeInForce="GTC",
        reduceOnly=True,
        positionIdx=0,
    )["result"]["orderId"]


def place_sl_stop(symbol: str, side: str, qty: Decimal, trigger: Decimal) -> str:
    """Reduce-only conditional market stop for this trade's quantity only."""
    info = instrument(symbol)
    return call(
        "place_order",
        category=CATEGORY,
        symbol=symbol,
        side=opposite(side),
        orderType="Market",
        qty=fmt(qty, info["qty_step"]),
        triggerPrice=fmt(quantize(trigger, info["tick_size"]), info["tick_size"]),
        # 2 = trigger when price falls to it (long stop), 1 = when it rises.
        triggerDirection=2 if side == "Buy" else 1,
        triggerBy="LastPrice",
        timeInForce="IOC",
        reduceOnly=True,
        closeOnTrigger=True,
        positionIdx=0,
    )["result"]["orderId"]


def cancel(symbol: str, order_id: str) -> bool:
    try:
        call("cancel_order", category=CATEGORY, symbol=symbol, orderId=order_id)
        return True
    except BybitError as exc:
        log.info("Cancel %s on %s did nothing: %s", order_id, symbol, exc)
        return False


def amend_order(
    symbol: str, order_id: str, qty: Decimal | None = None,
    price: Decimal | None = None, trigger_price: Decimal | None = None,
) -> None:
    """Change the quantity, limit price and/or trigger price of a live order."""
    info = instrument(symbol)
    params: dict[str, Any] = {"category": CATEGORY, "symbol": symbol, "orderId": order_id}
    if qty is not None:
        params["qty"] = fmt(qty, info["qty_step"])
    if price is not None:
        params["price"] = fmt(quantize(price, info["tick_size"]), info["tick_size"])
    if trigger_price is not None:
        params["triggerPrice"] = fmt(
            quantize(trigger_price, info["tick_size"]), info["tick_size"]
        )
    call("amend_order", **params)


def open_orders(symbol: str) -> dict[str, dict[str, Any]]:
    """Live orders for a symbol, keyed by order id (includes untriggered stops)."""
    result: dict[str, dict[str, Any]] = {}
    cursor = ""
    for _ in range(5):
        params: dict[str, Any] = {"category": CATEGORY, "symbol": symbol, "limit": 50}
        if cursor:
            params["cursor"] = cursor
        page = call("get_open_orders", **params).get("result", {})
        for order in page.get("list", []):
            if order.get("orderId"):
                result[order["orderId"]] = order
        cursor = page.get("nextPageCursor") or ""
        if not cursor:
            break
    return result


def order_state(symbol: str, order_id: str) -> dict[str, Any]:
    """Terminal state of an order that is no longer live."""
    items = call(
        "get_order_history",
        category=CATEGORY,
        symbol=symbol,
        orderId=order_id,
        limit=1,
    ).get("result", {}).get("list", [])
    return items[0] if items else {}


def positions() -> dict[tuple[str, str], dict[str, Any]]:
    """Open positions keyed by ``(symbol, side)``."""
    found: dict[tuple[str, str], dict[str, Any]] = {}
    cursor = ""
    for _ in range(5):
        params: dict[str, Any] = {
            "category": CATEGORY, "settleCoin": SETTLE_COIN, "limit": 200,
        }
        if cursor:
            params["cursor"] = cursor
        page = call("get_positions", **params).get("result", {})
        for item in page.get("list", []):
            if to_decimal(item.get("size")) > 0:
                found[(item["symbol"], item.get("side", ""))] = item
        cursor = page.get("nextPageCursor") or ""
        if not cursor:
            break
    return found


def closed_pnl(symbol: str) -> dict[str, dict[str, Any]]:
    """Recent realized PnL records for a symbol, keyed by closing order id."""
    try:
        records = call("get_closed_pnl", category=CATEGORY, symbol=symbol, limit=100) \
            .get("result", {}).get("list", [])
    except BybitError as exc:
        log.warning("closed-pnl lookup failed for %s: %s", symbol, exc)
        return {}
    return {r["orderId"]: r for r in records if r.get("orderId")}
