# NIFTY Options Scalper (Zerodha Kite)

An automated intraday system that **buys NIFTY 50 weekly options only**. It buys a **CE** on a bullish setup and a **PE** on a bearish setup, never sells (writes) options, and is controlled from your phone.

**Status: paper trading only.** Live order code exists but is locked behind a server-side switch, configured risk limits, a daily Kite login, your password and a typed confirmation. Read [`docs/STRATEGY_REVIEW.md`](docs/STRATEGY_REVIEW.md) before unlocking it.

---

## What it does

1. It watches the **NIFTY near-month futures** chart (it has real volume), plus NIFTY 50 spot and **India VIX**.
2. Every minute it labels the market, and only the strategies that suit that market may trade:

   | Market | How it's recognised | Strategies allowed |
   |---|---|---|
   | **Uptrend** | 5-min ADX ≥ 20, 5-min trend up, above VWAP, not choppy | Trend (A, C, D, F) buying **CE**, plus breakouts |
   | **Downtrend** | Same, mirrored | Trend (A, C, D, F) buying **PE**, plus breakouts |
   | **Range** | Two clear levels, each touched at least twice, at least 40 points apart | Range (H, I, J): CE near support, PE near resistance |
   | **Dead chop** | No trend and no clean range | Only squeeze (G) and opening (B, E) breakouts |
   | **Chaos** | 1-minute moves too violent | Nothing |

   The 10 strategies:

   | | Strategy | Group |
   |---|---|---|
   | A | VWAP momentum cross | trend |
   | B | 15-min opening range breakout | breakout |
   | C | VWAP / EMA 9 pullback | trend |
   | D | Trend-day continuation | trend |
   | E | Opening gap: gap-and-go or gap-fill | breakout |
   | F | Previous-day high/low break and retest | trend |
   | G | Volatility squeeze breakout | breakout |
   | H | Range edge bounce | range |
   | I | Failed breakout trap | range |
   | J | Option-chain OI support/resistance bounce (live only) | range |
   | K | Price action: pin bar / engulfing rejection at a key level (VWAP, PDH/PDL, opening range, round 100s, S/R) | with the trend, or either way in a range |
   | L | Price action: inside-bar breakout | trend |

   Range trades use **in-the-money** strikes (higher delta, less time decay), must fit their target inside the range, and are switched off on expiry day by default.
3. Trading is also blocked when:
   - **India VIX is spiking**
   - inside a **scheduled event window** (RBI, Fed, CPI, Budget) listed in `data/events.json`
   - on **expiry Tuesday** after the cut-off you choose
4. It picks the **nearest weekly expiry** and the ATM strike (or 1 strike in or out of the money). It checks the premium range and bid-ask spread, and sizes in **whole lots** (65 units each) within your ₹ limits. The profit target is **1.5× what the trade risks, net of all charges** (adjustable with `TARGET_RR`; fixed ₹ targets are still available).
5. **Fast scalping:** besides each completed 1-minute candle, it re-checks the still-forming candle every 3 seconds (`FAST_MODE`). It can buy the moment a level breaks instead of waiting up to a minute for the candle to close. Order fills and cancels from Zerodha arrive over the live WebSocket, so the app reacts immediately instead of polling. The decision loop runs every 0.1 s.
6. It buys with a marketable limit, then immediately places a **stop-loss order at Zerodha**. It exits on the premium target, the premium stop, NIFTY breaking the setup's level, a **time stop** (15 minutes by default, because bought options lose value while nothing happens), or the 15:10 square-off.
7. **Trailing stop:** at +1× risk the broker stop moves to breakeven (entry + charges). After that it follows 0.75× risk under the best premium, so a winner that turns back still exits in profit. With `LET_WINNERS_RUN=true` there is no fixed target and the trailing stop decides the exit.
8. **Tick recorder:** every live Kite tick is saved to `data/ticks/YYYY-MM-DD.csv.gz`. Kite keeps no tick history, so this builds your own second-by-second data for testing faster scalping later.
9. Limits: at most 3 trades a day, one position at a time, daily loss and profit stops, cooldowns, and no averaging or martingale.

## Phone dashboard (installable web app)

| Tab | Shows |
|---|---|
| **Home** | NIFTY 50 and India VIX; **Market** card (UPTREND / DOWNTREND / RANGE with its levels / NO-TRADE ZONE and why, OI support and resistance, ADX, opening gap, weekly expiry); net P&L for the day; trades used out of 3; Start / Pause; press-and-hold **Emergency stop** |
| **Position** | e.g. `NIFTY 23050 CE`, lots, premium paid / now / stop / target, NIFTY vs its exit level, time-stop countdown, broker SL status, premium chart, **Exit now** |
| **Signals** | Every setup, which option it chose, and why it was bought or skipped |
| **Backtest** | Pick the data (fresh download from Kite, last download, or a simulated demo), the period (3 months to 2 years), the target (1.0/1.5/2.0× risk) and market-type switching, then tap **Run**. It runs on your server with a progress bar, and you can close the app meanwhile. Results: one combined result for all strategies together with an equity curve, a pass / not-proven verdict for each strategy on data it hasn't seen, the reasons, and a CSV of every trade |
| **Stats** | Paper or live performance and results per strategy |
| **Settings** | Paper/live switch, daily Kite login, risk limits (read-only) |

---

## Run it on your own computer (paper trading, no static IP needed)

```bash
cd backend
pip install -r requirements-dev.txt
cp ../.env.example ../.env            # then edit it: set DASHBOARD_PASSWORD (a simple PIN), the key and the risk limits
python -m app.security key            # paste into MASTER_KEY
(cd ../frontend && npm ci && npm run build && rm -rf ../backend/static && cp -r out ../backend/static)
set -a; . ../.env; set +a
uvicorn app.main:app --host 0.0.0.0 --port 8000
```

- On the computer: open http://127.0.0.1:8000.
- On your phone, on the same Wi-Fi: open `http://<computer-ip>:8000`, enter your PIN and choose **Add to Home screen**. The phone stays logged in for 30 days. Set `COOKIE_SECURE=false` for this. Login locks for 15 minutes after 5 wrong tries. Use a long password instead of a PIN if you ever put the dashboard on a public domain.
- Without Kite it runs on **simulated** data with a fast clock (a yellow banner says so). Use that only to learn the app.
- With the paid Kite Connect plan: set `DATA_SOURCE=kite` and your key and secret, set the Kite redirect URL to `http://127.0.0.1:8000/api/kite/callback`, and each morning tap **Settings → Log in to Kite** on the computer. Then tap **Start** on your phone. This is **paper trading on live prices**.

Tests: `cd backend && pytest` (75 tests). One of them checks that the backtester *loses* money on random price data, which guards against an over-optimistic model.

## Backtest (in the app)

1. Log in to Kite for the day (**Settings → Log in to Kite**). Historical data needs the paid Kite Connect plan.
2. Open the **Backtest** tab, choose **Download from Kite**, a period and a target, and tap **Run**.

The app downloads 1-minute NIFTY 50, India VIX and continuous NIFTY futures through *your* login, on *your* server. Your API key and token never leave it. Then it walk-forward tests strategies A–I and shows the report. Later runs can use **Last download** to skip downloading.

- Same thing from a terminal: `python -m scripts.run_backtest --source kite --days 365` (or `--source saved` / `--source simulated`).
- `BACKTEST_WORKERS` (default 1) sets how many CPU cores it uses. Keep it at 1 on a small server during market hours so trading stays responsive.

Kite doesn't provide prices for expired weekly options, so the backtest **models option premiums** with Black-Scholes, using India VIX as the volatility, plus spread and slippage. Treat it as a filter for bad ideas, and use paper trading on real quotes as the real test. Strategy J needs live open-interest data, so it can only be judged through paper trading. If Kite doesn't serve continuous futures minute data, the backtest falls back to the NIFTY index and switches off the volume checks; the report says which one it used.

## Live trading later (needs a static IP)

Zerodha only accepts API orders from a whitelisted static IP. The easiest route is a small cloud server in India with a reserved IP. Put that IP in the Kite developer console (Profile → IP Whitelist). A domain is optional:

- `docker compose --profile https up -d --build` with `DOMAIN` set (automatic HTTPS), or
- `APP_BIND=<tailscale-ip>` and `docker compose up -d --build` with no domain, reached through Tailscale.

Follow the checklist in `docs/STRATEGY_REVIEW.md` before setting `LIVE_TRADING_ALLOWED=true`.

## Layout

```
backend/app/
  config.py      all settings (env vars), live-readiness checks
  charges.py     Zerodha option-buying charges + net-target solver
  options.py     option chain, strike selection, weekly expiry, Black-Scholes (backtest/sim only)
  indicators.py  VWAP/TWAP, EMA 9/21, RSI, Supertrend, ATR, ADX, VW momentum, ORB, S/R, gap, 5m alignment
  strategies/    A–E
  filters.py     regime filter, event/expiry blocks, option trade planner
  risk.py        daily risk governor (same in backtest, paper, live)
  backtest.py    option backtester (modelled premiums), metrics, walk-forward, deployment gate
  engine.py      order lifecycle, protective stops, reconciliation
  broker/        paper.py · kite_broker.py (both refuse any SELL larger than the position held)
  marketdata.py  Kite WebSocket feed (index, VIX, futures, options around ATM) + simulator
frontend/        Next.js + Tailwind + TradingView Lightweight Charts (installable web app)
events.example.json   copy to data/events.json and keep it updated
```

This is not financial advice. SEBI's own studies have found most individual F&O traders lose money.
