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
from config import EXECUTOR_THREADS, MARGIN_UTILISATION, log

_queue: "queue.Queue[int]" = queue.Queue()
_symbol_locks: dict[str, threading.Lock] = collections.defaultdict(threading.Lock)
_locks_guard = threading.Lock()
_started = False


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
    at most one unfilled entry per symbol per side exists at any time. Already
    filled trades are untouched and keep stacking.
    """
    for previous in db.pending_entries(trade["symbol"], trade["side"]):
        if previous["id"] == trade["id"]:
            continue
        if previous.get("entry_order_id"):
            ex.cancel(previous["symbol"], previous["entry_order_id"])
        db.update_trade(previous["id"], {
            "status": "cancelled",
            "close_reason": "superseded",
            "reserved_margin": 0.0,
        })
        log.info("Trade %s superseded by trade %s", previous["id"], trade["id"])


def auto_stop_loss(
    side: str, entry: Decimal, tp: Decimal, qty: Decimal,
    settings: dict[str, Any], tick: Decimal,
) -> tuple[Decimal | None, str]:
    """Derive the stop loss price from the take profit, per the SL mode.

    ``risk_reward`` keeps expected profit / loss at the configured ratio using
    the quantity actually being traded, so lot-step rounding cannot distort it.
    ``fixed_loss`` makes a stop cost exactly the configured amount.
    Returns ``(price, explanation)``; a ``None`` price means keep the webhook's.
    """
    mode = settings.get("sl_mode", "webhook")
    if mode == "webhook" or qty <= 0:
        return None, "from webhook"

    expected_profit = qty * abs(tp - entry)
    if mode == "risk_reward":
        ratio = Decimal(str(settings.get("risk_reward") or 0))
        if ratio <= 0:
            return None, "from webhook (risk_reward not set)"
        loss = expected_profit / ratio
        note = f"risk_reward 1:{ratio} of {expected_profit:.2f}"
    elif mode == "fixed_loss":
        loss = Decimal(str(settings.get("max_loss") or 0))
        note = f"fixed loss {loss}"
    else:
        return None, "from webhook (unknown sl_mode)"

    if loss <= 0:
        return None, "from webhook (loss target not set)"

    distance = max(loss / qty, tick * 2)
    price = entry - distance if side == "Buy" else entry + distance
    price = ex.quantize(price, tick)

    valid = price > 0 and (price < entry if side == "Buy" else price > entry)
    if not valid:
        return None, "from webhook (derived stop was not usable)"
    return price, note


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
            info = ex.instrument(symbol)
            qty, sizing = ex.size_position(symbol, entry, tp, target_profit)
            leverage = ex.apply_leverage(symbol, db.resolve_leverage(symbol))
        except ex.BybitError as exc:
            _fail(trade_id, str(exc))
            return

        # The take profit drives the stop loss when an auto SL mode is on.
        derived_sl, sl_note = auto_stop_loss(
            side, entry, tp, qty, settings, info["tick_size"]
        )
        if derived_sl is not None:
            db.update_trade(trade_id, {"sl_price": float(derived_sl)})
            trade["sl_price"] = float(derived_sl)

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
        log.info(
            "Trade %s: %s %s limit %s qty=%s lev=%sx tp=%s sl=%s (%s) "
            "(expected profit %s%s)",
            trade_id, side, symbol, entry, qty, leverage, trade["tp_price"],
            trade["sl_price"], sl_note, sizing["expected_profit"],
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
