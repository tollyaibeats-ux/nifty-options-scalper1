# Deploy on Railway (paper trading + backtesting only)

This setup is for **paper trading and backtesting from your phone**. It never places real orders:
`LIVE_TRADING_ALLOWED=false`, and Railway's shared outbound IPs can't meet Zerodha's static-IP
rule for API orders anyway.

## 1. Create the service
1. railway.com → **New Project → Deploy from GitHub repo** → pick this repository.
2. Railway reads `railway.json` and builds the `Dockerfile` (the phone dashboard is built in the same image).
3. Service **Settings**:
   - **Region:** Southeast Asia (Singapore), the closest to India.
   - **Replicas:** 1 (already set in `railway.json`; never run 2, because the trading engine must be a single copy).
   - **Serverless / App sleeping:** off (already set in `railway.json`).

## 2. Add a Volume
Service → **Volumes → New Volume**, mount path **`/app/data`**.
Trades, the encrypted Kite token, downloaded history, backtest reports and recorded ticks are stored there and survive redeploys.

## 3. Variables
Service → **Variables → Raw Editor**, paste and fill in:

```
RAILWAY_RUN_UID=0
DASHBOARD_PASSWORD=<a long password, not a PIN – this app is on the public internet>
SESSION_DAYS=30
COOKIE_SECURE=true
MASTER_KEY=<a Fernet key – generate one with: python -m app.security key>
KITE_API_KEY=<from developers.kite.trade>
KITE_API_SECRET=<from developers.kite.trade>
DATA_SOURCE=kite
LIVE_TRADING_ALLOWED=false

MAX_LOTS=3
MAX_POSITION_VALUE=36000
MAX_LOSS_PER_TRADE=1500
MAX_DAILY_LOSS=3000
DAILY_PROFIT_LIMIT=6000
MAX_TRADES_PER_DAY=3
TARGET_MODE=total_net
TARGET_AMOUNT=3000

PAPER_CAPITAL=100000
BACKTEST_WORKERS=1
RECORD_TICKS=true
```

`RAILWAY_RUN_UID=0` lets the app write to the volume (Railway mounts volumes as root).
All other settings and their defaults are listed in `.env.example`.

## 4. Public address
Service → **Settings → Networking → Generate Domain**. The app listens on Railway's `PORT` automatically.
You get e.g. `https://nifty-options-scalper1-production.up.railway.app`.

## 5. Kite
developers.kite.trade → your app → **Redirect URL**:
`https://<your-railway-domain>/api/kite/callback`

## 6. Use it on your phone
1. Open your Railway address in Safari → log in → **Share → Add to Home Screen**.
2. Every trading morning: **Settings → Log in to Kite**, then **Home → Start** (paper trading on live prices).
3. **Backtest** tab → *Download from Kite* → **Run**.

## Costs and housekeeping
- Railway bills by usage. Running all day plus backtests uses CPU, so check the bill after the first week. You can stop the service on weekends.
- Recorded ticks grow the volume by tens of MB per trading day. Set `RECORD_TICKS=false` if you don't need them.
