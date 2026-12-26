"""Signal queue and executor pool.

The webhook thread only enqueues. These worker threads do the exchange work:
size the position, set leverage, place the limit entry. Work is serialised per
symbol so concurrent signals on the same symbol cannot race on leverage,
supersede logic or the margin check, while different symbols run in parallel.
"""

from __future__ import annotations

import collections
import queue
import threading
from decimal import Decimal
from typing import Any

import db
import exchange as ex
import sizing_check
from config import EXECUTOR_THREADS, MARGIN_UTILISATION, log

_queue: "queue.Queue[int]" = queue.Queue()
_symbol_locks: dict[str, threading.Lock] = collections.defaultdict(threading.Lock)
_locks_guard = threading.Lock()
_started = False

ENTRY_READBACK_CHECKS = 3


def symbol_lock(symbol: str) -> threading.Lock:
    with _locks_guard:
        return _symbol_locks[symbol]


def submit(trade_id: int) -> None:
    _queue.put(trade_id)


def queue_depth() -> int:
    return _queue.qsize()


def _fail(trade_id: int, message: str, **extra: Any) -> None:
    log.error("Trade %s rejected: %s", trade_id, message)
    db.update_trade(trade_id, {
        "status": "failed",
        "error": message[:500],
        "reserved_margin": 0.0,
        **extra,
    })


def _cancel_superseded(trade: dict[str, Any]) -> None:
    """Mirror the Pine script: a new signal replaces the resting entry.

    The script calls strategy.cancel() on the previous same-direction limit, so
    a new signal replaces a not-yet-filled entry. Partial fills are left
    working and tracked by the monitor; they are not duplicates.
    """
    for previous in db.pending_entries(trade["symbol"], trade["side"]):
        if previous["id"] == trade["id"]:
            continue
        if previous.get("entry_order_id"):
            order_id = previous["entry_order_id"]
            order = ex.open_orders(trade["symbol"]).get(order_id)
            if order is None:
                order = ex.order_state(trade["symbol"], order_id)
                if not order:
                    continue
                if ex.to_decimal(order.get("cumExecQty")) > 0:
                    log.info(
                        "Trade %s has a fill; leaving it to the monitor",
                        previous["id"],
                    )
                    continue
            else:
                if ex.to_decimal(order.get("cumExecQty")) > 0:
                    log.info(
                        "Trade %s has a partial fill; leaving its entry order to the monitor",
                        previous["id"],
                    )
                    continue
                if not _cancel_confirmed(trade["symbol"], order_id):
                    log.warning(
                        "Trade %s entry cancel not confirmed; leaving it to the monitor",
                        previous["id"],
                    )
                    continue
                final = ex.order_state(trade["symbol"], order_id)
                if not final:
                    continue
                if ex.to_decimal(final.get("cumExecQty")) > 0:
                    log.info(
                        "Trade %s filled while being superseded; leaving it to the monitor",
                        previous["id"],
                    )
                    continue
        db.update_trade(previous["id"], {
            "status": "cancelled",
            "close_reason": "superseded",
            "reserved_margin": 0.0,
        })
        log.info("Trade %s superseded by trade %s", previous["id"], trade["id"])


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


def _verify_resting(
    trade_id: int, symbol: str, order_id: str, entry: Decimal, qty: Decimal,
    leverage: int,
) -> bool:
    """Entry check 2: read the resting order back three times.

    Each wrong quantity or price is amended before the next read-back. If the
    order is still wrong after the third check it is cancelled and the trade
    fails. If the cancel cannot be confirmed the trade stays pending, with the
    problem on it, so the monitor still tracks the order instead of leaving it
    live with nothing watching it. Returns False when the trade was failed.
    """
    problem = ""
    amended = False
    for check in range(1, ENTRY_READBACK_CHECKS + 1):
        try:
            found = sizing_check.check_resting_order(2, symbol, order_id, entry, qty)
        except sizing_check.SizingCheckError as exc:
            problem = str(exc)
        except ex.BybitError as exc:
            log.warning(
                "Trade %s: entry read-back %d/%d failed: %s",
                trade_id, check, ENTRY_READBACK_CHECKS, exc,
            )
            if check == ENTRY_READBACK_CHECKS:
                sizing_check.record(trade_id, 2, "unverified", expected=qty, detail=str(exc))
                return True
            continue
        else:
            if found:
                result = "corrected" if amended else "pass"
                sizing_check.record(
                    trade_id, 2, result, expected=qty, actual=qty,
                    detail=f"{order_id}; read-back {check}/{ENTRY_READBACK_CHECKS}",
                )
                return True
            problem = f"entry order {order_id} not found on Bybit"
            if check == ENTRY_READBACK_CHECKS:
                log.warning("Trade %s: %s", trade_id, problem)
                sizing_check.record(trade_id, 2, "unverified", expected=qty, detail=problem)
                return True
            log.warning(
                "Trade %s: %s; retrying read-back %d/%d",
                trade_id, problem, check + 1, ENTRY_READBACK_CHECKS,
            )
            continue

        if check < ENTRY_READBACK_CHECKS:
            log.error(
                "Trade %s: %s; amending before read-back %d/%d",
                trade_id, problem, check + 1, ENTRY_READBACK_CHECKS,
            )
            try:
                ex.amend_order(symbol, order_id, qty=qty, price=entry)
                amended = True
            except ex.BybitError as exc:
                log.error("Trade %s: amend failed: %s", trade_id, exc)
        else:
            log.error(
                "Trade %s: %s after %d read-backs",
                trade_id, problem, ENTRY_READBACK_CHECKS,
            )

    sizing_check.record(trade_id, 2, "fail", expected=qty, detail=problem)
    if _cancel_confirmed(symbol, order_id):
        final = ex.order_state(symbol, order_id)
        filled = ex.to_decimal(final.get("cumExecQty"))
        if not final or filled > 0:
            # The order may have filled while it was being corrected. Keep the
            # trade pending so the monitor attaches exits to the real quantity.
            log.warning(
                "Trade %s: entry order ended with %s filled; leaving it to the monitor",
                trade_id, filled,
            )
            db.update_trade(trade_id, {"error": problem[:500]})
            return True
        _fail(trade_id, problem, qty=float(qty), leverage=leverage,
              entry_order_id=order_id)
        return False
    message = f"{problem}; cancel NOT confirmed, order {order_id} may still be live"
    log.critical("Trade %s: %s", trade_id, message)
    db.update_trade(trade_id, {"error": message[:500]})
    return True


def _execute(trade_id: int) -> None:
    trade = db.get_trade(trade_id)
    if not trade or trade["status"] != "queued":
        return

    symbol, side = trade["symbol"], trade["side"]
    settings = db.get_settings()

    with symbol_lock(symbol):
        if not settings["trading_enabled"]:
            _fail(trade_id, "trading is disabled in settings")
            return

        pair = db.get_symbol(symbol)
        if pair is None:
            _fail(
                trade_id,
                f"{symbol} is not in the trading pair list; add it in the "
                f"dashboard with a leverage before sending signals for it",
            )
            return
        if not pair["enabled"]:
            _fail(trade_id, f"{symbol} is disabled in the trading pair list")
            return

        _cancel_superseded(trade)

        if not settings["allow_opposite_direction"]:
            other = db.active_sides(symbol) - {side}
            if other:
                _fail(
                    trade_id,
                    f"a {other.pop()} trade on {symbol} is still active and Bybit "
                    f"nets positions, so an opposite entry would reduce it",
                )
                return

        cap = settings["max_concurrent_per_symbol"]
        if db.count_open(symbol) >= cap:
            _fail(
                trade_id,
                f"{symbol} already has {cap} open trades (Bybit allows 10 "
                f"conditional stop orders per symbol)",
            )
            return

        entry = Decimal(str(trade["limit_price"]))
        tp = Decimal(str(trade["tp_price"]))
        target_profit = Decimal(str(settings["target_profit"]))

        try:
            qty, sizing = ex.size_position(symbol, entry, tp, target_profit)
            leverage = ex.apply_leverage(symbol, db.resolve_leverage(symbol))
        except ex.BybitError as exc:
            _fail(trade_id, str(exc))
            return

        required = qty * entry / Decimal(leverage)
        try:
            free = ex.available_balance() - Decimal(str(db.reserved_margin_total()))
        except ex.BybitError as exc:
            _fail(trade_id, f"could not read wallet balance: {exc}")
            return

        if free <= 0 or required > free * Decimal(str(MARGIN_UTILISATION)):
            _fail(
                trade_id,
                f"insufficient free margin: need {required:.2f} at {leverage}x, "
                f"{free:.2f} uncommitted",
                qty=float(qty), leverage=leverage,
            )
            return

        # Entry check 1 runs before anything is sent to Bybit.
        try:
            stored = db.get_trade(trade_id) or trade
            sizing_check.check_presubmit(
                symbol, entry, tp, target_profit, qty, sizing, stored,
                Decimal(str(db.get_settings()["target_profit"])),
            )
        except (sizing_check.SizingCheckError, ex.BybitError) as exc:
            sizing_check.record(trade_id, 1, "fail", detail=str(exc))
            _fail(trade_id, str(exc), qty=float(qty), leverage=leverage)
            return
        sizing_check.record(
            trade_id, 1, "pass", expected=qty, actual=qty,
            detail=f"expected profit {sizing['expected_profit']}"
            + (f", raised to {sizing['bumped_to']}" if sizing["bumped_to"] else ""),
        )

        db.update_trade(trade_id, {
            "qty": float(qty),
            "leverage": leverage,
            "target_profit": float(target_profit),
            "reserved_margin": float(required),
        })

        try:
            order_id = ex.place_limit_entry(
                symbol, side, qty, entry, link_id=trade.get("signal_id") or ""
            )
        except ex.BybitError as exc:
            _fail(trade_id, str(exc), qty=float(qty), leverage=leverage)
            return

        db.update_trade(trade_id, {"status": "pending", "entry_order_id": order_id})
        if not _verify_resting(trade_id, symbol, order_id, entry, qty, leverage):
            return
        log.info(
            "Trade %s: %s %s limit %s qty=%s lev=%sx tp=%s sl=%s "
            "(expected profit %s%s)",
            trade_id, side, symbol, entry, qty, leverage, trade["tp_price"],
            trade["sl_price"], sizing["expected_profit"],
            f", size bumped to {sizing['bumped_to']}" if sizing["bumped_to"] else "",
        )


def _worker() -> None:
    while True:
        trade_id = _queue.get()
        try:
            _execute(trade_id)
        except Exception as exc:  # a worker must never die
            log.exception("Executor crashed on trade %s", trade_id)
            _fail(trade_id, f"executor error: {exc}")
        finally:
            _queue.task_done()


def start() -> None:
    global _started
    if _started:
        return
    _started = True
    for index in range(EXECUTOR_THREADS):
        threading.Thread(target=_worker, name=f"exec-{index + 1}", daemon=True).start()
    log.info("Executor pool started (%d threads)", EXECUTOR_THREADS)

    orphans = db.requeue_orphans()
    for trade_id in orphans:
        submit(trade_id)
    if orphans:
        log.info("Requeued %d signal(s) left over from the last run", len(orphans))
