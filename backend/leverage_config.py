"""Per-symbol leverage configuration.

Symbols not listed here fall back to DEFAULT_LEVERAGE.
Keys must be the Bybit linear perpetual symbol (no ``.P`` suffix).
"""

LEVERAGE_CONFIG = {
    "BTCUSDT": 50,
    "ETHUSDT": 50,
    "SOLUSDT": 20,
    "FARTCOINUSDT": 75,
    # Symbols not listed default to 10x
}

DEFAULT_LEVERAGE = 10


def get_leverage(symbol: str) -> int:
    """Return the configured leverage for ``symbol``."""
    if not symbol:
        return DEFAULT_LEVERAGE
    return int(LEVERAGE_CONFIG.get(symbol.upper(), DEFAULT_LEVERAGE))
