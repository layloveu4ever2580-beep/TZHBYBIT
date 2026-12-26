# Bybit Money Management Bot

A trading bot that receives webhook signals from TradingView, automatically calculates position sizes based on a target profit, and places orders on Bybit. Includes a React dashboard for monitoring trades in real time.

The repository is four parts that work together but ship independently:

- **`backend/` + `frontend/`** — the live trading bot and its dashboard (this is the bulk of the README).
- **`pinescript/`** — the TradingView strategy that generates the webhook signals.
- **`extension/`** — StratOptimizer, a Chrome side-panel tool for sweeping the strategy's inputs and building trade reports. See [Browser extension](#browser-extension-stratoptimizer).
- **`sweep-runner/`** — OPBOT, a planned cloud tool that finds the best EMA settings per Bybit USDT perpetual. See [OPBOT sweep runner](#opbot-sweep-runner).

## Features

- Limit order entry at the exact price the strategy asks for
- Automatic position sizing from a target profit and the limit entry price
- Per-trade reduce-only TP limit + SL stop pair, so stacked trades exit independently
- Millisecond webhook acknowledgement with an idempotent signal id (TradingView retries are ignored)
- Executor pool for parallel execution across symbols, serialised per symbol
- Monitor loop for fill detection, sibling cancellation, reconciliation and exit-leg repair
- Trading pairs managed from the dashboard, each with its own leverage, validated as USDT perpetuals
- Pastel dashboard theme with day and night modes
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
more fills?        -> amend TP/SL to the cumulative filled qty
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
│   └── src/
│       ├── App.jsx           Dashboard shell, take profit, stats, trade table
│       ├── TradingPairs.jsx  Add pairs and set per-symbol leverage
│       └── index.css         Pastel theme, day and night
├── pinescript/             TradingView Pine Script strategies
│   ├── 4ema_fib_strategy.pine              4 EMA + Fib strategy with webhook alerts
│   └── trade_status_labels_strategy.pine   Same strategy with numbered on-chart trade labels
├── extension/              StratOptimizer Chrome extension (input sweeps + reports)
│   ├── manifest.json       MV3 manifest, side panel + content scripts
│   └── src/
│       ├── background.js     Service worker
│       ├── bridge.js         MAIN-world bridge into TradingView's chart model
│       ├── content.js        Isolated-world content script
│       └── panel/            Side panel UI (optimize, reports, monthly)
├── reports/                Generated report workbooks
│   └── output/             .xlsx exports land here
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

### Entry sizing check

The limit price comes from the signal; the bot derives the quantity so that `qty * |tp - limit|` equals the target profit. Each trade is verified five times, one check per stage of its life (`backend/sizing_check.py`), and every result is stored per trade:

1. **pre_placement**: the quantity is re-derived from the formula (and the stored signal, current target and order payload are compared) before anything is sent
2. **order_accepted**: the resting limit order is read back up to three times, with an amend between failed checks, and its quantity and price compared
3. **filled**: the filled quantity is compared with what the target profit needs
4. **exits_attached**: the TP and SL legs are read back from Bybit and compared with the position quantity and the signal's TP/SL prices
5. **open**: on a later monitor pass, the live position, both legs and the profit at TP are checked again

When the exchange holds less than the target needs, the bot corrects it instead of rejecting the trade. A wrong resting order is amended in place (check 2). A partially filled entry is left working; every monitor pass reads its cumulative fill and amends the existing TP and SL legs to match. If the entry order ends with a shortfall, a top-up limit order is placed at the trade's own limit for the missing quantity (check 3). A top-up can partial-fill too, so the monitor keeps adding the remaining quantity until the target is reached. A top-up needs free margin within `MARGIN_UTILISATION` and is never raised to the exchange minimum; if it cannot be placed the trade keeps running at the filled size and the check is recorded as `uncorrectable`. Legs that differ are amended (checks 4 and 5).

Failure behaviour: if check 1 fails nothing is sent and the trade is `failed` with the reason. If check 2 cannot be fixed the order is cancelled and the cancel is confirmed on Bybit before the trade is marked `failed`; if the cancel cannot be confirmed the trade stays `pending` with the problem in `error` and a critical log line, so the monitor still tracks the order. If Bybit cannot return the data for a check the result is `unverified` and the trade continues. A quantity raised to the exchange minimum quantity or notional makes the profit exceed the target; that is accepted. If the exchange maximum quantity cannot reach the target, check 1 fails and no order is sent.

Results are `pass`, `tracking`, `corrected`, `uncorrectable`, `unverified` or `fail`. Read them from `GET /api/trades/:id/checks` (full history) or the `checks` field of each trade in `GET /api/trades` (latest per check). Run the tests from `backend/` with `python -m unittest discover -s tests -v`.

## Exchange limits that shape the design

Bybit allows 500 active orders per symbol but only **10 conditional (stop) orders per symbol**, per the [place order documentation](https://bybit-exchange.github.io/docs/v5/order/create-order). Every open trade holds one conditional SL, so concurrency is capped at `MAX_CONCURRENT_PER_SYMBOL` (default 8, leaving headroom).

This matters for backtest parity: the Pine script runs `pyramiding=50`, which the exchange cannot reproduce. Re-run the backtest with `pyramiding=8` before trusting live results against it.

Three other deliberate divergences:

- **Opposite directions.** Bybit nets positions, so a short entry while longs are open would reduce them instead of opening a short. The bot rejects opposite-direction signals while a trade on that symbol is active. Set `allow_opposite_direction` in settings to permit them.
- **Partial fills.** The entry order stays on the book. Every monitor pass reads the cumulative fill and amends the TP and SL to that quantity, so an order filled in several pieces ends with the full quantity protected. The entry is only replaced by top-up orders if it ends or is cancelled with a shortfall.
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
| `LOG_LEVEL` | Logging level (`DEBUG`, `INFO`, `WARNING`, ...) | `INFO` |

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

### The Pine scripts

Two versions of the same 4 EMA + Fibonacci strategy live in `pinescript/`:

- **`4ema_fib_strategy.pine`** — the version that sends webhook alerts to the bot. Both scripts run `pyramiding=50` and model Bybit taker fees (`commission_value=0.055`) plus 2 ticks of slippage.
- **`trade_status_labels_strategy.pine`** — the same strategy with numbered on-chart trade labels, used as the source of truth for win/loss tracking and for the extension's reports.

Because TradingView holds one net position per symbol, the built-in Strategy Tester does not describe the fib brackets accurately: winners get truncated by opposite signals before take profit. The scripts carry their own independent trade tracker (resolving each confirmed signal from its own fib levels by price touches) which is what the on-chart labels and the extension read, rather than the Strategy Tester.

## API Endpoints

| Method | Endpoint | Description |
|---|---|---|
| GET | `/health` | Health check, queue depth, credential and auth status |
| GET | `/api/test-bybit` | Diagnostic: test Bybit API connectivity |
| GET | `/api/settings` | Get bot settings |
| POST | `/api/settings` | Update bot settings |
| POST | `/webhook` | Receive trade signals (returns `202`) |
| GET | `/api/trades` | List trades with aggregate stats |
| GET | `/api/trades/:id/checks` | The five entry sizing checks recorded for a trade |
| PATCH | `/api/trades/:id/target-profit` | Move an open trade's TP limit to a new target profit |
| POST | `/api/sync-trades` | Run a monitor pass immediately |
| GET | `/api/symbols` | List configured trading pairs |
| POST | `/api/symbols` | Add a pair with its leverage |
| PATCH | `/api/symbols/:symbol` | Change leverage, or pause/resume the pair |
| DELETE | `/api/symbols/:symbol` | Remove a pair (blocked while it has active trades) |

Settings: `target_profit`, `trading_enabled`, `max_concurrent_per_symbol`, `allow_opposite_direction`.

## Trading pairs and leverage

Pairs are managed from the dashboard, not from a file. Each pair stores its own leverage, which is applied on Bybit the moment you save it.

- Only USDT perpetuals are accepted. Dated futures, non-USDT settlement and non-trading contracts are rejected with the reason shown.
- Leverage above the contract maximum is clamped to what Bybit allows, and the applied value is reported back.
- **Signals for symbols that are not in the list are rejected.** Add a pair before pointing alerts at it.
- Pause a pair to stop new entries while its existing trades keep being managed. Removing a pair is blocked while it has active trades.

`backend/leverage_config.py` now only seeds the list on first run and supplies the fallback default, so an existing deployment keeps trading what it already knew about.

## Take profit

The take profit amount is the one money-management dial, and it sets position size:

```
qty = target_profit / |tp - limit|
```

rounded down to the lot step, then raised to the exchange minimum quantity or notional if needed. Changing it affects trades placed **afterwards**; trades already resting or open keep the size they were given.

The take profit and stop loss **prices** come from the Pine script's Fib levels and are used as sent, which keeps the bot's risk identical to the backtest.

## Browser extension (StratOptimizer)

`extension/` is a separate Chrome (Manifest V3) side-panel extension for tuning and reporting on the Pine strategy. It is independent of the trading bot: it drives TradingView directly and does not talk to the backend.

What it does:

- **Optimize** — sweeps a Pine strategy's inputs across ranges you define, reads each result from the strategy's own Pine `table` and the Strategy Tester, and reports the best combination for the metric you choose. A combination cap guards against ranges that expand into tens of thousands of runs.
- **Run-id handshake** — the strategy declares an `Optimizer Run ID` input and echoes it into a `RUN` row of its results table. The optimizer writes a new id with every combination and accepts only a read that echoes it back, which is proof the numbers belong to the combination just written. That replaces the fixed step delay, which existed only to cover the race where the previous combination's values get read twice and mistaken for settled. Step delay drops to 0, poll to 50ms. Hit **Use fast timing** in the Optimize tab once the handshake is detected. Strategies without it still work, on the old delay-based timing.
- **Skip reordered duplicates** — the 4 EMA lengths reach the strategy's logic only through `math.max`/`math.min` of the whole set, so `{20,50,100,200}` and `{200,100,50,20}` are the same backtest. When numbered inputs like `EMA 1–4 Length` are swept together, the optimizer tests each *set* of values once instead of all 24 orderings, which cuts a four-axis sweep by up to 24x (20 values per axis: 160,000 combos becomes 8,855). Before relying on it, the run writes one combination and a swapped version of it to the chart and compares the full metric signature; if anything changes, that group runs in full and the report says why. Toggle it off in the Optimize tab's Configuration block.
- **Reports** — stores each optimization run, with filtering, sorting, a heatmap view, and CSV/JSON export.
- **Monthly** — builds a win/loss grid (one column per month, two rows per symbol) as an Excel workbook, using the months from the strategy's own Backtesting Date Range. It attributes each trade to its confirmation candle and refuses to build unless its replay reproduces the strategy's own win/loss table, unless you override that. Generated workbooks land in `reports/output/`.
- **Settings** — run timing (step delay, poll interval, stable-sample count, settle timeout), a combination cap, and an optional chime when a run finishes.

It reads values through TradingView's internal chart model rather than by scraping rendered pixels, so results come straight from the strategy's Pine `table` cells and the Strategy Tester report.

### Loading it

1. Open `chrome://extensions` and enable **Developer mode**
2. Click **Load unpacked** and select the `extension/` folder
3. Open a TradingView chart with a Pine strategy applied, then open the StratOptimizer side panel and hit **Detect**

The extension only runs on `tradingview.com/chart/*` pages. It stores runs locally with the `storage`/`unlimitedStorage` permissions and needs a valid TradingView session; it does not bypass any TradingView paywall.

## Deployment (DigitalOcean Droplet)

Tested on a 1 vCPU / 1 GB Ubuntu 24.04 droplet in SGP1, which keeps latency to Bybit low. Substitute your own IP for `YOUR_IP` throughout.

### 1. Docker and swap

The React bundle is built inside the image, and Node can exhaust 1 GB of RAM without swap.

```bash
ssh root@YOUR_IP

apt update && apt install -y docker.io docker-compose-v2
fallocate -l 2G /swapfile && chmod 600 /swapfile && mkswap /swapfile && swapon /swapfile
echo '/swapfile none swap sw 0 0' >> /etc/fstab

# Confirm both landed before continuing
docker --version && docker compose version && swapon --show
```

### 2. Clone

```bash
cd /opt
git clone https://github.com/layloveu4ever2580-beep/TZHBYBIT.git
cd TZHBYBIT
```

### 3. Configure

Write the environment file. The quoted `'EOF'` keeps every value literal, so a `$` inside an API secret is safe:

```bash
cat > .env << 'EOF'
BYBIT_API_KEY=your_key
BYBIT_API_SECRET=your_secret
BYBIT_TESTNET=false
WEBHOOK_SECRET=
ALLOWED_ORIGINS=same-origin
PORT=10000
EOF
chmod 600 .env
```

Now generate the webhook token and inject it, rather than pasting it by hand. Generating it on the droplet keeps it out of your clipboard and any chat log:

```bash
sed -i "s|^WEBHOOK_SECRET=.*|WEBHOOK_SECRET=$(openssl rand -hex 32)|" .env
grep WEBHOOK_SECRET .env      # this value goes in the TradingView webhook URL
```

Leaving a literal placeholder in `WEBHOOK_SECRET` is worse than leaving it empty: `/health` will report `webhook_authenticated: true` while the endpoint is guarded by a string anyone reading this file can guess.

`docker compose` reads this file at the repository root and fails if it is missing, so create it before building.

### 4. Build and run

```bash
docker compose up -d --build
curl -s localhost:10000/health
```

Health must report `credentials_configured: true` and `webhook_authenticated: true`. If the second is false the secret was not picked up, and the webhook is open.

### 5. HTTPS with Caddy

The Ubuntu archive package lags, so use the official repo:

```bash
apt install -y debian-keyring debian-archive-keyring apt-transport-https curl gnupg
curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/gpg.key' \
  | gpg --dearmor -o /usr/share/keyrings/caddy-stable-archive-keyring.gpg
curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/debian.deb.txt' \
  | tee /etc/apt/sources.list.d/caddy-stable.list
apt update && apt install -y caddy
```

`sslip.io` resolves `YOUR_IP.sslip.io` to `YOUR_IP`, which is enough for Let's Encrypt to issue a certificate without owning a domain:

```bash
cat > /etc/caddy/Caddyfile << 'EOF'
# Browsers that visit the bare IP get sent to the hostname that has a
# certificate. Without this, Caddy's automatic HTTPS redirects the IP to
# https://YOUR_IP, which no certificate can cover, and the browser reports
# ERR_SSL_PROTOCOL_ERROR. The explicit http:// scheme stops Caddy from
# attempting to issue a certificate for the IP.
http://YOUR_IP {
    redir https://YOUR_IP.sslip.io{uri} permanent
}

YOUR_IP.sslip.io {
    reverse_proxy localhost:10000
}
EOF
caddy validate --config /etc/caddy/Caddyfile
systemctl restart caddy
```

Always reach the bot through `https://YOUR_IP.sslip.io`, never `https://YOUR_IP`. Certificate authorities do not issue certificates for bare IP addresses, which is the whole reason the `sslip.io` hostname is used.

### 6. Firewall

```bash
ufw allow 22 && ufw allow 80 && ufw allow 443 && ufw enable
```

The compose file binds the API to `127.0.0.1`, so Caddy is the only route in. Docker writes its own iptables rules and publishes past `ufw`, so that loopback binding is what actually protects the API, not the firewall.

### 7. Lock the API key to the droplet

Add the droplet IPv4 to the key's IP allowlist in Bybit's API management. This is the highest-value step here: it makes a leaked key useless from any other address.

### 8. Point TradingView at it

```
https://YOUR_IP.sslip.io/webhook?token=YOUR_WEBHOOK_SECRET
```

Verify from your own machine first:

```bash
curl https://YOUR_IP.sslip.io/health
```

### 9. Protect the dashboard

The dashboard has no login of its own. Generate a hash and put basic auth in front of it:

```bash
caddy hash-password            # prompts for the password, prints a bcrypt hash
```

```
YOUR_IP.sslip.io {
    handle /webhook* {
        reverse_proxy localhost:10000
    }
    handle {
        basic_auth {
            youruser PASTE_THE_BCRYPT_HASH
        }
        reverse_proxy localhost:10000
    }
}
```

The `/webhook` path stays unauthenticated at the proxy layer because TradingView cannot send basic auth credentials; that route is protected by `WEBHOOK_SECRET` instead.

## Operations

Update after pushing code changes:

```bash
cd /opt/TZHBYBIT && git pull && docker compose up -d --build
```

Watch what the bot is doing:

```bash
docker compose logs -f              # follow
docker compose logs --tail 200      # recent
docker compose restart              # restart without rebuilding
```

The trade database lives in the `bot-data` volume at `/data/trades.db` and survives rebuilds. To back it up or inspect it:

```bash
# Consistent copy: WAL mode means a plain cat can miss recent commits
docker compose exec bot python -c "import os,sqlite3; s=sqlite3.connect(os.environ['DB_PATH']); d=sqlite3.connect('/data/backup.db'); s.backup(d); d.close()"
docker compose cp bot:/data/backup.db ./trades-backup.db

docker compose exec bot python -c "import db; print(db.get_settings())"
```

## Troubleshooting

### Browser shows ERR_SSL_PROTOCOL_ERROR

You are visiting `https://YOUR_IP`. No certificate authority issues certificates for bare IP addresses, so the handshake cannot succeed. Use `https://YOUR_IP.sslip.io` instead. The Caddyfile above redirects the bare IP to the hostname so this fails gracefully.

### 502 Bad Gateway from the hostname

Caddy is running and TLS is working, but nothing is listening on `localhost:10000`. Diagnose on the droplet:

```bash
cd /opt/TZHBYBIT
docker compose ps                  # is the container up, or restarting?
docker compose logs --tail 50      # why did it exit?
grep -E '^PORT' .env               # must be PORT=10000
ss -lntp | grep 10000              # is anything bound?
curl -s localhost:10000/health     # does the app answer locally?
```

Most common causes:

- **Docker is not installed.** If `docker compose ps` prints `Command 'docker' not found`, step 1 was skipped. Caddy can be installed and serving TLS perfectly while there is no application behind it, so the browser error looks identical to a misconfiguration. Install `docker.io` and `docker-compose-v2`, then build.
- **`PORT` missing from `.env`.** The compose file falls back to `5001`, so the container publishes on `127.0.0.1:5001` while Caddy proxies `10000`. Set `PORT=10000` and re-run `docker compose up -d --build`.
- **Container never started.** Check `docker compose logs`. A React build killed by the OOM reaper on a 1 GB droplet means the swap step was skipped.
- **Container is restarting in a loop.** Usually a bad `.env` value; the logs name the offending variable.

### /health says `webhook_authenticated: false`

`WEBHOOK_SECRET` is empty or was not read from `.env`. Until it is set, `/webhook` will act on any well-formed request that reaches it.

### TradingView alerts fire but no trades appear

Check the webhook URL includes `?token=<your secret>`. Without it the endpoint returns 401 and the alert fails silently, since TradingView does not surface the response. Confirm what the server expects:

```bash
grep WEBHOOK_SECRET /opt/TZHBYBIT/.env
```

Test the URL by hand with an empty body. A `400 expected a JSON body` means the token was accepted; a `401 unauthorized` means it was not. Neither can place an order:

```bash
curl -s -X POST -H 'Content-Type: application/json' -d '{}' \
  'https://YOUR_IP.sslip.io/webhook?token=YOUR_SECRET'
```

Also confirm the symbol is in the Trading pairs list, and that Trading is enabled. Both rejections are recorded as `failed` trades with the reason shown in the dashboard.

### Alerts arrive but no orders appear

Check `docker compose logs` for the rejection reason. Signals are refused when trading is disabled in settings, when the bracket geometry is wrong for the side, when an opposite-direction trade on that symbol is still active, when the per-symbol concurrency cap is reached, or when free margin is insufficient. Every rejection is stored as a `failed` trade with the reason visible in the dashboard.

## Going live checklist

- [ ] `WEBHOOK_SECRET` set, and `/health` reports `webhook_authenticated: true`
- [ ] Droplet IP added to the Bybit API key allowlist
- [ ] API key expiry noted; the bot stops trading when it lapses
- [ ] `target_profit` set small for the first session
- [ ] `max_concurrent_per_symbol` set to 1 until the write path is proven
- [ ] Backtest re-run at `pyramiding=8` to match the exchange's 10 conditional order cap
- [ ] First trade watched end to end in the logs: entry placed, fill detected, TP and SL both present on Bybit, one fills, sibling cancelled
- [ ] Basic auth in front of the dashboard

The write path to Bybit (`place_order`, the stop's `triggerDirection` polarity, and the field shapes returned on a real fill) is exercised for the first time by your first live signal. Read-only diagnostics cannot cover it. Consider one minimum-size trade on a cheap symbol as a deliberate first test.

## OPBOT sweep runner

`sweep-runner/` finds the best EMA settings for each Bybit USDT perpetual with the strategy in `pinescript/`. Its full guide is [sweep-runner/OPBOT.md](sweep-runner/OPBOT.md).

Status: the coin filter, sweep plan, ranking, settings page and checkpoint file are built and tested. The Chrome driver, letter loop and cloud packaging are not built yet.

### Mind map

```mermaid
mindmap
  root((TZHBYBIT))
    Trading bot
      backend
        main.py webhook and API
        executor.py sizing and entry
        monitor.py fills and exits
        exchange.py Bybit V5 client
        db.py SQLite trades
      frontend
        React dashboard
        Trading pairs and leverage
      Rules
        One TP and SL per trade
        Target profit sets size
        Five-stage sizing check
    Pine strategy
      4ema_fib_strategy.pine
        4 EMA ribbon
        Fib entry, TP and SL
        Webhook alert JSON
        Section 8.5 trade tracker
      trade_status_labels_strategy.pine
    StratOptimizer extension
      Optimize tab
        Parameter ranges
        Run ID handshake
        Duplicate skip
      Reports tab
      Monthly tab
    OPBOT sweep runner
      Coin list
        Bybit instruments-info API
        USDT linear perpetuals
        Leverage 20x or more
        Listed 365 days or more
        30m candles on day 365 ago
        Letter groups, digits first
      Sweep plan
        Sweep A, EMA 1
          50 to 550, step 1
          501 runs
          EMA 4 fixed at 1000
        Sweep B, EMA 4
          600 to 1500, step 3
          301 runs
          EMA 1 = best from sweep A
        EMA 2 and EMA 3 fixed at 550
        802 runs per coin
      Ranking
        Win rate metric
        30 resolved trades minimum
        Best run per coin
        Top 3 per letter
      Settings page
        Loopback only, 127.0.0.1
        Origin check on save
        Saves data/settings.json
      Checkpoint
        Atomic state.json write
        Resume after restart
      Built and tested
        35 unit tests
      Not built yet
        Chrome driver
        Letter loop
        Docker image
        Droplet
      Risks
        TradingView terms
        Overfitting
        Small samples
```

### Sweep order

```
Coin list (Bybit API)
  -> filter: USDT, 20x+, 1 year history
  -> per coin:
       sweep A: EMA 1 (EMA 4 = 1000)
         -> best EMA 1 for this coin
       sweep B: EMA 4 (EMA 1 = best from A)
  -> rank by win rate after each letter
  -> report: top 3 per letter
```

## License

MIT
