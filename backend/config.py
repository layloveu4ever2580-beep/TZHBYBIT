"""Environment configuration and logging setup."""

from __future__ import annotations

import logging
import os

from dotenv import load_dotenv

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
load_dotenv(os.path.join(BASE_DIR, ".env"))

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s %(levelname)-8s [%(threadName)s] %(message)s",
)
log = logging.getLogger("bot")

# --- Bybit ---
API_KEY = os.getenv("BYBIT_API_KEY", "").strip()
API_SECRET = os.getenv("BYBIT_API_SECRET", "").strip()
TESTNET = os.getenv("BYBIT_TESTNET", "false").strip().lower() in ("1", "true", "yes")
CATEGORY = "linear"
SETTLE_COIN = "USDT"

# --- Server ---
PORT = int(os.getenv("PORT", "5001"))
WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET", "").strip()
ALLOWED_ORIGINS = os.getenv("ALLOWED_ORIGINS", "http://localhost:3000").strip()
DB_PATH = os.getenv("DB_PATH", os.path.join(BASE_DIR, "data", "trades.db"))

# --- Pipeline ---
EXECUTOR_THREADS = int(os.getenv("EXECUTOR_THREADS", "3"))
MONITOR_INTERVAL = int(os.getenv("MONITOR_INTERVAL", "5"))

# Bybit allows 10 conditional (stop) orders per symbol, and every open trade
# holds one. 8 leaves headroom for retries and manual orders.
MAX_CONCURRENT_PER_SYMBOL = int(os.getenv("MAX_CONCURRENT_PER_SYMBOL", "8"))

DEFAULT_TARGET_PROFIT = float(os.getenv("DEFAULT_TARGET_PROFIT", "10"))
MARGIN_UTILISATION = float(os.getenv("MARGIN_UTILISATION", "0.95"))

if not WEBHOOK_SECRET:
    log.warning(
        "WEBHOOK_SECRET is not set - /webhook is UNAUTHENTICATED and anyone who "
        "can reach this server can open live positions."
    )
