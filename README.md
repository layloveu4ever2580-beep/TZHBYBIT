# Bybit Money Management Bot

A trading bot that receives webhook signals from TradingView, automatically calculates position sizes based on a target profit, and places orders on Bybit. Includes a React dashboard for monitoring trades in real time.

## Features

- Limit order entry at the exact price the strategy asks for
- Automatic position sizing from a target profit and the limit entry price
- Per-trade reduce-only TP limit + SL stop pair, so stacked trades exit independently
- Millisecond webhook acknowledgement with an idempotent signal id (TradingView retries are ignored)
- Executor pool for parallel execution across symbols, serialised per symbol
- Monitor loop for fill detection, sibling cancellation, reconciliation and exit-leg repair
- Leverage configuration per trading pair
- Superseded resting entries cancelled when a new same-direction signal arrives
- Margin reservation so resting entries cannot oversubscribe the account
- Real-time dashboard with per-trade PnL, light/dark theme, responsive layout
- Failed and cancelled order tracking with error details
- Retry with exponential backoff on Bybit rate limits

## How it works

```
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
```

Every trade carries its own TP/SL order pair rather than using position-level TP/SL. That is what lets several simultaneous trades on one symbol exit at independent levels, since Bybit nets positions but not orders.

Position size comes from the target profit and the limit entry price: `qty = target_profit / |tp - limit|`, rounded down to the lot step, then raised to the exchange minimum quantity or notional if needed. Because the Pine script places entry, TP and SL at fixed fractions of the same Fib range, sizing by target profit also holds risk per trade roughly constant.

## Architecture

```
├── backend/                Flask API + serves React dashboard
│   ├── main.py             Webhook validation, trade API, static serving
│   ├── executor.py         Signal queue + executor pool (sizing, leverage, entry)
│   ├── monitor.py          Fill detection, exit attachment, sibling cancel, reconcile
│   ├── exchange.py         Bybit V5 client, retries, instrument metadata, sizing
│   ├── db.py               SQLite persistence and trade lifecycle
│   ├── config.py           Environment configuration
│   └── leverage_config.py  Per-symbol leverage settings
├── frontend/               React + Vite dashboard (built into backend/dist)
│   └── src/App.jsx         Trading dashboard UI
├── pinescript/             TradingView Pine Script strategy
│   └── 4ema_fib_strategy.pine
├── Dockerfile              Multi-stage: builds React, runs Flask
├── docker-compose.yml
└── render.yaml
```

### Trade lifecycle

| Status | Meaning |
|---|---|
| `queued` | accepted from the webhook, waiting for an executor thread |
| `pending` | limit entry resting on the exchange |
| `open` | entry filled, TP limit + SL stop attached |
| `closed` | TP or SL filled, or the position disappeared |
| `cancelled` | resting entry never filled (superseded, target hit first, or cancelled on Bybit) |
| `failed` | rejected by validation, sizing, the margin check, or Bybit |

## Exchange limits that shape the design

Bybit allows 500 active orders per symbol but only **10 conditional (stop) orders per symbol**, per the [place order documentation](https://bybit-exchange.github.io/docs/v5/order/create-order). Every open trade holds one conditional SL, so concurrency is capped at `MAX_CONCURRENT_PER_SYMBOL` (default 8, leaving headroom).

This matters for backtest parity: the Pine script runs `pyramiding=50`, which the exchange cannot reproduce. Re-run the backtest with `pyramiding=8` before trusting live results against it.

Three other deliberate divergences:

- **Opposite directions.** Bybit nets positions, so a short entry while longs are open would reduce them instead of opening a short. The bot rejects opposite-direction signals while a trade on that symbol is active. Set `allow_opposite_direction` in settings to permit them.
- **Partial fills.** If a resting entry is partially filled, the bot cancels the remainder and attaches exits to the filled quantity, keeping one trade to one exit pair.
- **Target hit before fill.** The script only cancels a resting entry when it is flat, so the bot does the same. Once trades are stacked on a symbol, a resting entry survives until it fills or a newer signal supersedes it.

## Quick Start

### Prerequisites

- Python 3.10+
- Node.js 18+
- Bybit API key and secret

### Backend

```bash
cd backend
copy .env.example .env      # cp on macOS/Linux
# Edit .env with your Bybit API credentials before running
pip install -r requirements.txt
python main.py
```

### Frontend

```bash
cd frontend
npm install
npm run dev
```

The dashboard runs at `http://localhost:3000` and the API at `http://localhost:5001`. The Vite dev server proxies `/api`, `/health`, and `/webhook` to the backend.

### Docker

```bash
docker compose up --build
```

## Environment Variables

| Variable | Description | Default |
|---|---|---|
| `BYBIT_API_KEY` | Bybit API key | — |
| `BYBIT_API_SECRET` | Bybit API secret | — |
| `BYBIT_TESTNET` | Use testnet | `false` |
| `PORT` | Backend port | `5001` |
| `WEBHOOK_SECRET` | Secret token for webhook auth | — |
| `ALLOWED_ORIGINS` | CORS allowed origins (`same-origin` disables CORS) | `http://localhost:3000` |
| `EXECUTOR_THREADS` | Executor pool size | `3` |
| `MONITOR_INTERVAL` | Monitor loop interval in seconds | `5` |
| `MAX_CONCURRENT_PER_SYMBOL` | Open trades allowed per symbol (max 10) | `8` |
| `DEFAULT_TARGET_PROFIT` | Initial target profit in USDT | `10` |
| `MARGIN_UTILISATION` | Fraction of free margin the bot may commit | `0.95` |
| `DB_PATH` | SQLite database path | `backend/data/trades.db` |

**If `WEBHOOK_SECRET` is empty, `/webhook` accepts any request that can reach it and will open live positions.** Always set it before exposing the bot to the internet.

## Webhook Usage

Send a POST request to `/webhook` with the following JSON body:

```json
{
  "id": "Long_18422",
  "ticker": "BTCUSDT",
  "action": "buy",
  "limit": 64000,
  "entry": 64000,
  "tp": 70000,
  "sl": 62000
}
```

- `id`: Unique signal id. Makes the webhook idempotent and becomes the Bybit `orderLinkId`. Generated from the signal if omitted.
- `ticker` (required): Symbol, `.P` suffix is stripped automatically
- `action` (required): `buy` or `sell` (case-insensitive)
- `limit` (required): Entry price for the limit order, falls back to `entry`
- `tp` (required): Take profit price — reduce-only limit order after the entry fills
- `sl` (required): Stop loss price — reduce-only conditional stop after the entry fills

Geometry is validated up front: a buy needs `sl < limit < tp`, a sell needs `tp < limit < sl`. The response is `202 Accepted` with the trade id; the result of execution shows up in the dashboard and the `/api/trades` feed.

Pine's `alert()` can only send a body, so authenticate through the URL: `https://your-server/webhook?token=YOUR_SECRET`. An `X-Webhook-Secret` header, `Authorization: Bearer`, or a `secret` field in the body also work.

## TradingView Setup

1. Copy the Pine Script from `pinescript/4ema_fib_strategy.pine` into TradingView
2. Create an alert with condition set to **"alert() function calls only"**
3. Set the webhook URL to `https://your-server/webhook?token=YOUR_SECRET`
4. The alert fires on the confirmation bar close, before the limit entry fills, so the bot places the resting entry itself

## API Endpoints

| Method | Endpoint | Description |
|---|---|---|
| GET | `/health` | Health check, queue depth, credential and auth status |
| GET | `/api/test-bybit` | Diagnostic: test Bybit API connectivity |
| GET | `/api/settings` | Get bot settings |
| POST | `/api/settings` | Update bot settings |
| POST | `/webhook` | Receive trade signals (returns `202`) |
| GET | `/api/trades` | List trades with aggregate stats |
| PATCH | `/api/trades/:id/target-profit` | Move an open trade's TP limit to a new target profit |
| POST | `/api/sync-trades` | Run a monitor pass immediately |

Settings: `target_profit`, `trading_enabled`, `max_concurrent_per_symbol`, `allow_opposite_direction`.

## Leverage Config

Edit `backend/leverage_config.py` to set per-symbol leverage:

```python
LEVERAGE_CONFIG = {
    "BTCUSDT": 50,
    "ETHUSDT": 50,
    "SOLUSDT": 20,
    "FARTCOINUSDT": 75,
    # Symbols not listed default to 10x
}
```

Values above the instrument maximum are clamped to what Bybit allows.

## Deployment (DigitalOcean Droplet)

```bash
# 1. SSH into your droplet
ssh root@YOUR_IP

# 2. Install Docker and add swap (1 GB droplets can OOM during the React build)
apt update
apt install -y docker.io docker-compose-v2
fallocate -l 2G /swapfile && chmod 600 /swapfile && mkswap /swapfile && swapon /swapfile
echo '/swapfile none swap sw 0 0' >> /etc/fstab

# 3. Clone and configure
cd /opt
git clone https://github.com/layloveu4ever2580-beep/TZHBYBIT.git
cd TZHBYBIT
openssl rand -hex 32          # use this as WEBHOOK_SECRET below
cat > .env << 'EOF'
BYBIT_API_KEY=your_key
BYBIT_API_SECRET=your_secret
BYBIT_TESTNET=false
WEBHOOK_SECRET=your_long_random_secret
ALLOWED_ORIGINS=same-origin
PORT=10000
EOF

# 4. Build and run
docker compose up -d --build

# 5. Set up HTTPS with Caddy (official repo; the Ubuntu archive package lags)
apt install -y debian-keyring debian-archive-keyring apt-transport-https curl gnupg
curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/gpg.key' \
  | gpg --dearmor -o /usr/share/keyrings/caddy-stable-archive-keyring.gpg
curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/debian.deb.txt' \
  | tee /etc/apt/sources.list.d/caddy-stable.list
apt update && apt install -y caddy

# sslip.io resolves YOUR_IP.sslip.io to YOUR_IP, so Let's Encrypt can issue a cert
echo 'YOUR_IP.sslip.io {
    reverse_proxy localhost:10000
}' > /etc/caddy/Caddyfile
systemctl restart caddy

# 6. Open firewall
ufw allow 80
ufw allow 443
ufw allow 22
ufw enable
```

To update after code changes:

```bash
cd ~/Leby
git pull
docker compose up -d --build
```

After the droplet is up:

- Add the droplet's IPv4 to the Bybit API key IP allowlist, so a leaked key is useless from anywhere else.
- Set `WEBHOOK_SECRET` and append `?token=YOUR_SECRET` to the TradingView webhook URL.
- The compose file binds the API to `127.0.0.1`, so Caddy is the only route in. Docker publishes past `ufw`, so keep it that way rather than relying on the firewall alone.

The dashboard has no login. Behind Caddy, restrict it with basic auth or an IP allowlist if the droplet is publicly reachable.

## License

MIT
