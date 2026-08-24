"""Bybit Money Management Bot - HTTP layer.

    TradingView alert (JSON, one per signal)
        |
        v  POST /webhook          <- validates and returns in milliseconds
    Signal queue
        |
        v  executor pool (3 threads)
    size position -> set leverage -> place LIMIT entry
        |
        v  monitor loop (every 5s)
    entry filled?      -> attach reduce-only TP limit + SL stop
    TP or SL filled?   -> cancel the sibling, close the record
    position gone?     -> reconcile and clean up

Every trade carries its own TP/SL order pair rather than using position-level
TP/SL, which is what lets several simultaneous trades on one symbol exit at
independent levels: Bybit nets positions but not orders.
"""

from __future__ import annotations

import hmac
import json
import os
from decimal import Decimal, InvalidOperation
from typing import Any

from flask import Flask, jsonify, request, send_from_directory
from flask_cors import CORS

import db
import exchange as ex
import executor
import monitor
from config import (
    ALLOWED_ORIGINS,
    API_KEY,
    API_SECRET,
    BASE_DIR,
    PORT,
    TESTNET,
    WEBHOOK_SECRET,
    log,
)
from leverage_config import DEFAULT_LEVERAGE

DIST_DIR = os.path.join(BASE_DIR, "dist")

app = Flask(__name__, static_folder=None)

if ALLOWED_ORIGINS.lower() in ("same-origin", "none", ""):
    log.info("CORS disabled (same-origin only)")
else:
    origins = [o.strip() for o in ALLOWED_ORIGINS.split(",") if o.strip()]
    CORS(app, resources={r"/api/*": {"origins": origins}})
    log.info("CORS enabled for %s", origins)


# --------------------------------------------------------------------------- #
# Request helpers
# --------------------------------------------------------------------------- #

def read_payload() -> dict[str, Any]:
    """TradingView posts the alert body as text/plain, not application/json."""
    payload = request.get_json(silent=True)
    if isinstance(payload, dict):
        return payload
    raw = (request.get_data(as_text=True) or "").strip()
    if raw:
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            pass
    return {}


def authorized(payload: dict[str, Any]) -> bool:
    """alert() can only send a body, so ?token= is the usual TradingView route."""
    if not WEBHOOK_SECRET:
        return True
    provided = (
        request.headers.get("X-Webhook-Secret")
        or request.headers.get("Authorization", "").removeprefix("Bearer ").strip()
        or request.args.get("token", "")
        or str(payload.get("secret", ""))
    )
    return bool(provided) and hmac.compare_digest(provided, WEBHOOK_SECRET)


def validate_signal(payload: dict[str, Any]) -> dict[str, Any]:
    """Pure validation, no network calls, so the webhook returns immediately."""
    symbol = ex.normalize_symbol(str(payload.get("ticker", "")))
    if not symbol:
        raise ValueError("'ticker' is required")

    action = str(payload.get("action", "")).strip().capitalize()
    if action not in ("Buy", "Sell"):
        raise ValueError("'action' must be 'buy' or 'sell'")

    def number(*names: str, required: bool = True) -> Decimal | None:
        for name in names:
            raw = payload.get(name)
            if raw in (None, ""):
                continue
            try:
                value = Decimal(str(raw))
            except InvalidOperation as exc:
                raise ValueError(f"'{name}' is not a valid number") from exc
            if value <= 0:
                raise ValueError(f"'{name}' must be greater than zero")
            return value
        if required:
            raise ValueError(f"'{names[0]}' is required")
        return None

    limit = number("limit", "entry")
    tp = number("tp")
    sl = number("sl")

    # The alert fires on the confirmation bar, before the limit entry fills, so
    # the live price sits on the far side of the limit. Only the bracket
    # geometry can be checked here.
    if action == "Buy" and not (sl < limit < tp):
        raise ValueError(f"Buy needs sl < limit < tp, got {sl} / {limit} / {tp}")
    if action == "Sell" and not (tp < limit < sl):
        raise ValueError(f"Sell needs tp < limit < sl, got {tp} / {limit} / {sl}")

    signal_id = str(payload.get("id", "")).strip()
    if not signal_id:
        signal_id = f"{action}_{symbol}_{limit}"

    return {
        "signal_id": signal_id[:64],
        "symbol": symbol,
        "side": action,
        "limit_price": float(limit),
        "tp_price": float(tp),
        "sl_price": float(sl),
    }


# --------------------------------------------------------------------------- #
# Routes
# --------------------------------------------------------------------------- #

@app.get("/health")
def health():
    return jsonify({
        "status": "ok",
        "time": db.now_iso(),
        "testnet": TESTNET,
        "credentials_configured": bool(API_KEY and API_SECRET),
        "webhook_authenticated": bool(WEBHOOK_SECRET),
        "queue_depth": executor.queue_depth(),
    })


@app.post("/webhook")
def webhook():
    payload = read_payload()
    if not authorized(payload):
        log.warning("Rejected unauthorized webhook from %s", request.remote_addr)
        return jsonify({"error": "unauthorized"}), 401
    if not payload:
        return jsonify({"error": "expected a JSON body"}), 400

    try:
        signal = validate_signal(payload)
    except ValueError as exc:
        log.warning("Rejected signal %s: %s", payload, exc)
        return jsonify({"error": str(exc)}), 400

    existing = db.get_by_signal_id(signal["signal_id"])
    if existing:
        # TradingView retries on timeout; the id makes the webhook idempotent.
        return jsonify({
            "accepted": False,
            "duplicate": True,
            "trade_id": existing["id"],
            "status": existing["status"],
        })

    trade_id = db.insert_trade({
        **signal,
        "status": "queued",
        "source": "webhook",
        "payload": json.dumps(payload)[:4000],
    })
    executor.submit(trade_id)
    log.info("Queued trade %s from signal %s", trade_id, signal["signal_id"])

    return jsonify({
        "accepted": True,
        "trade_id": trade_id,
        "queue_depth": executor.queue_depth(),
    }), 202


@app.get("/api/trades")
def read_trades():
    try:
        limit = min(int(request.args.get("limit", 500)), 2000)
    except ValueError:
        limit = 500

    trades = db.list_trades(limit)
    closed = [t for t in trades if t["status"] == "closed"]
    wins = [t for t in closed if (t["realized_pnl"] or 0) > 0]
    return jsonify({
        "trades": trades,
        "stats": {
            "total": len(trades),
            "queued": sum(1 for t in trades if t["status"] == "queued"),
            "pending": sum(1 for t in trades if t["status"] == "pending"),
            "open": sum(1 for t in trades if t["status"] == "open"),
            "closed": len(closed),
            "cancelled": sum(1 for t in trades if t["status"] == "cancelled"),
            "failed": sum(1 for t in trades if t["status"] == "failed"),
            "realized_pnl": round(sum(t["realized_pnl"] or 0 for t in closed), 4),
            "unrealized_pnl": round(
                sum(t["unrealized_pnl"] or 0 for t in trades if t["status"] == "open"), 4
            ),
            "win_rate": round(len(wins) / len(closed) * 100, 1) if closed else None,
            "queue_depth": executor.queue_depth(),
        },
    })


@app.patch("/api/trades/<int:trade_id>/target-profit")
def update_target_profit(trade_id: int):
    body = read_payload()
    try:
        target_profit = Decimal(str(body.get("target_profit")))
    except (InvalidOperation, TypeError):
        return jsonify({"error": "target_profit must be a number"}), 400
    if target_profit <= 0:
        return jsonify({"error": "target_profit must be greater than zero"}), 400

    trade = db.get_trade(trade_id)
    if not trade:
        return jsonify({"error": "trade not found"}), 404
    if trade["status"] != "open":
        return jsonify({
            "error": f"trade is {trade['status']}; only open trades can be adjusted",
        }), 409
    if not trade.get("tp_order_id"):
        return jsonify({"error": "trade has no TP order to move"}), 409

    qty = ex.to_decimal(trade.get("filled_qty") or trade.get("qty"))
    entry = ex.to_decimal(trade.get("entry_price"))
    if qty <= 0 or entry <= 0:
        return jsonify({"error": "trade has no fill price or quantity"}), 409

    info = ex.instrument(trade["symbol"])
    distance = target_profit / qty
    new_tp = entry + distance if trade["side"] == "Buy" else entry - distance
    new_tp = ex.quantize(new_tp, info["tick_size"])
    if new_tp <= 0:
        return jsonify({"error": "resulting take profit price is not valid"}), 400

    ex.call(
        "amend_order",
        category=ex.CATEGORY,
        symbol=trade["symbol"],
        orderId=trade["tp_order_id"],
        price=ex.fmt(new_tp, info["tick_size"]),
    )
    db.update_trade(trade_id, {
        "target_profit": float(target_profit),
        "tp_price": float(new_tp),
    })
    return jsonify({"ok": True, "trade": db.get_trade(trade_id)})


@app.post("/api/sync-trades")
def sync_trades():
    return jsonify({"ok": True, **monitor.run_once()})


@app.get("/api/settings")
def read_settings():
    settings = db.get_settings()
    settings["testnet"] = TESTNET
    return jsonify(settings)


# --------------------------------------------------------------------------- #
# Trading pairs
# --------------------------------------------------------------------------- #

def validate_pair(raw_symbol: str, raw_leverage: Any) -> tuple[str, int, int]:
    """Check the symbol is a USDT perpetual and clamp leverage to its maximum."""
    symbol = ex.normalize_symbol(str(raw_symbol))
    if not symbol:
        raise ValueError("'symbol' is required")

    try:
        leverage = int(raw_leverage)
    except (TypeError, ValueError) as exc:
        raise ValueError("'leverage' must be a whole number") from exc
    if leverage < 1:
        raise ValueError("'leverage' must be at least 1")

    info = ex.instrument(symbol)  # raises BybitError for unknown symbols

    if info["contract_type"] and info["contract_type"] != "LinearPerpetual":
        raise ValueError(
            f"{symbol} is a {info['contract_type']}, not a perpetual. This bot "
            f"only trades USDT perpetual futures."
        )
    if info["settle_coin"] and info["settle_coin"] != ex.SETTLE_COIN:
        raise ValueError(f"{symbol} settles in {info['settle_coin']}, not USDT")
    if info["trading_status"] and info["trading_status"] != "Trading":
        raise ValueError(f"{symbol} is not currently trading ({info['trading_status']})")

    max_leverage = int(info["max_leverage"])
    return symbol, min(leverage, max_leverage), max_leverage


@app.get("/api/symbols")
def read_symbols():
    return jsonify({"symbols": db.list_symbols(), "default_leverage": DEFAULT_LEVERAGE})


@app.post("/api/symbols")
def add_symbol():
    body = read_payload()
    try:
        symbol, leverage, max_leverage = validate_pair(
            body.get("symbol", ""), body.get("leverage", DEFAULT_LEVERAGE)
        )
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400

    applied = ex.apply_leverage(symbol, leverage)
    row = db.upsert_symbol(symbol, applied, max_leverage, enabled=True)
    log.info("Pair %s added at %sx (max %sx)", symbol, applied, max_leverage)
    return jsonify({
        "ok": True,
        "symbol": row,
        "clamped": applied != int(body.get("leverage", applied)),
    }), 201


@app.patch("/api/symbols/<symbol>")
def edit_symbol(symbol: str):
    existing = db.get_symbol(symbol)
    if not existing:
        return jsonify({"error": "symbol is not in the pair list"}), 404

    body = read_payload()
    leverage = body.get("leverage", existing["leverage"])
    try:
        name, clamped, max_leverage = validate_pair(existing["symbol"], leverage)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400

    enabled = bool(body.get("enabled", existing["enabled"]))
    applied = ex.apply_leverage(name, clamped) if enabled else clamped
    row = db.upsert_symbol(name, applied, max_leverage, enabled=enabled)
    return jsonify({"ok": True, "symbol": row})


@app.delete("/api/symbols/<symbol>")
def remove_symbol(symbol: str):
    row = db.get_symbol(symbol)
    if not row:
        return jsonify({"error": "symbol is not in the pair list"}), 404

    active = db.active_trade_count(row["symbol"])
    if active:
        return jsonify({
            "error": f"{row['symbol']} has {active} active trade(s); disable it "
                     f"instead so existing trades keep being managed",
        }), 409

    db.delete_symbol(row["symbol"])
    log.info("Pair %s removed", row["symbol"])
    return jsonify({"ok": True, "removed": row["symbol"]})


@app.post("/api/preview-stop-loss")
def preview_stop_loss():
    """Show where the stop would land for a hypothetical trade, before it exists."""
    body = read_payload()
    try:
        symbol = ex.normalize_symbol(str(body.get("symbol", "")))
        side = str(body.get("side", "Buy")).capitalize()
        tp_pct = Decimal(str(body.get("tp_distance_pct", "1")))
    except (InvalidOperation, TypeError):
        return jsonify({"error": "invalid preview parameters"}), 400
    if not symbol or side not in ("Buy", "Sell") or tp_pct <= 0:
        return jsonify({"error": "symbol, side and tp_distance_pct are required"}), 400

    settings = db.get_settings()
    info = ex.instrument(symbol)
    entry = ex.last_price(symbol)
    distance = entry * tp_pct / Decimal(100)
    tp = entry + distance if side == "Buy" else entry - distance

    qty, sizing = ex.size_position(
        symbol, entry, tp, Decimal(str(settings["target_profit"]))
    )
    sl, note = executor.auto_stop_loss(
        side, entry, tp, qty, settings, info["tick_size"]
    )
    leverage = db.resolve_leverage(symbol)
    loss = float(qty * abs(entry - sl)) if sl else None

    return jsonify({
        "symbol": symbol,
        "side": side,
        "entry": float(entry),
        "tp": float(tp),
        "sl": float(sl) if sl else None,
        "sl_source": note,
        "qty": float(qty),
        "leverage": leverage,
        "margin": float(qty * entry / Decimal(leverage)),
        "expected_profit": float(sizing["expected_profit"]),
        "expected_loss": loss,
    })


@app.post("/api/settings")
def write_settings():
    body = read_payload()
    updates: dict[str, Any] = {}

    if "target_profit" in body:
        try:
            value = float(body["target_profit"])
        except (TypeError, ValueError):
            return jsonify({"error": "target_profit must be a number"}), 400
        if value <= 0:
            return jsonify({"error": "target_profit must be greater than zero"}), 400
        updates["target_profit"] = value

    if "max_concurrent_per_symbol" in body:
        try:
            value = int(body["max_concurrent_per_symbol"])
        except (TypeError, ValueError):
            return jsonify({"error": "max_concurrent_per_symbol must be an integer"}), 400
        if not 1 <= value <= 10:
            return jsonify({
                "error": "max_concurrent_per_symbol must be 1-10 (Bybit allows 10 "
                         "conditional stop orders per symbol)",
            }), 400
        updates["max_concurrent_per_symbol"] = value

    if "sl_mode" in body:
        mode = str(body["sl_mode"])
        if mode not in ("webhook", "risk_reward", "fixed_loss"):
            return jsonify({
                "error": "sl_mode must be webhook, risk_reward or fixed_loss",
            }), 400
        updates["sl_mode"] = mode

    for key, low, high in (("risk_reward", 0.1, 100.0), ("max_loss", 0.01, 100000.0)):
        if key in body:
            try:
                value = float(body[key])
            except (TypeError, ValueError):
                return jsonify({"error": f"{key} must be a number"}), 400
            if not low <= value <= high:
                return jsonify({"error": f"{key} must be between {low} and {high}"}), 400
            updates[key] = value

    for flag in ("trading_enabled", "allow_opposite_direction"):
        if flag in body:
            updates[flag] = bool(body[flag])

    if not updates:
        return jsonify({"error": "no valid settings provided"}), 400
    return jsonify(db.save_settings(updates))


@app.get("/api/test-bybit")
def test_bybit():
    positions = ex.positions()
    return jsonify({
        "ok": True,
        "testnet": TESTNET,
        "server_time": ex.call("get_server_time")["time"],
        "available_balance": float(ex.available_balance()),
        "reserved_margin": db.reserved_margin_total(),
        "open_positions": [
            {"symbol": symbol, "side": side, "size": pos.get("size"),
             "unrealised_pnl": pos.get("unrealisedPnl")}
            for (symbol, side), pos in positions.items()
        ],
    })


# --------------------------------------------------------------------------- #
# Dashboard
# --------------------------------------------------------------------------- #

@app.get("/")
@app.get("/<path:path>")
def dashboard(path: str = ""):
    if path.startswith("api/"):
        return jsonify({"error": "not found"}), 404
    if not os.path.isdir(DIST_DIR):
        return jsonify({
            "error": "dashboard not built",
            "hint": "run 'npm run build' in frontend/ or use docker compose",
        }), 404
    if path and os.path.isfile(os.path.join(DIST_DIR, path)):
        return send_from_directory(DIST_DIR, path)
    return send_from_directory(DIST_DIR, "index.html")


@app.errorhandler(Exception)
def handle_unexpected(exc: Exception):
    if isinstance(exc, ex.BybitError):
        return jsonify({"error": str(exc)}), 502
    code = getattr(exc, "code", 500)
    if isinstance(code, int) and code < 500:
        return jsonify({"error": getattr(exc, "description", str(exc))}), code
    log.exception("Unhandled error")
    return jsonify({"error": "internal server error"}), 500


db.init_db()
executor.start()
monitor.start()


if __name__ == "__main__":
    log.info(
        "Listening on port %s (testnet=%s, credentials=%s)",
        PORT, TESTNET, bool(API_KEY and API_SECRET),
    )
    app.run(host="0.0.0.0", port=PORT, debug=False, use_reloader=False)
