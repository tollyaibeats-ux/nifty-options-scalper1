# Strategy and risk review: NIFTY weekly options, buy side only

Read this before enabling live trading. It covers the strategy logic, assumptions, risk limits, backtest status and execution safeguards, as your spec requires.

---

## 1. Profit target: why it is now a multiple of risk

**The default target is 1.5× the trade's risk, net of all charges** (`TARGET_MODE=risk_multiple`, `TARGET_RR=1.5`).

Example: premium ₹120, premium stop ₹110, 1 lot.
- **Risk:** ₹10 × 65 + about ₹65 charges ≈ ₹715.
- **Target:** about ₹1,070 net, which works out to a premium of about ₹138.

Why not a fixed ₹1:
- Round-trip charges for one lot of NIFTY options are about ₹60–85 (table below).
- A ₹1-per-unit target (₹65 per lot) against a normal ₹500–1,000 stop needs a win rate above 90% to break even.
- In testing, the ₹1 target produced **zero trades**: every setup failed the reward:risk check.

With a 1.5× target you break even at about a **40% win rate**, which is realistic for option buying. On the same simulated data it took 167 trades instead of 0. Simulated profit means nothing, but it shows the trades now get through the filters.

| Target | Break-even win rate | Simulated trades / win rate (pipeline check only) |
|---|---|---|
| 1.0× risk | 50% | 192 / 48% |
| **1.5× risk (default)** | **40%** | 167 / 38% |
| 2.0× risk | 33% | 150 / 33% |

The fixed modes are still there if you want them: `TARGET_MODE=per_share` (₹ per unit) or `total_net` (₹ per trade), with `TARGET_AMOUNT`. Let the walk-forward and paper results decide between 1.0, 1.5 and 2.0× risk.

**Charges per round trip** (₹20 per order, STT 0.15% of premium on the sell side, exchange 0.03553%, stamp, SEBI, GST, plus 1 tick of slippage per side):

| Premium | Lots (×65) | Charges | Premium rise just to break even |
|---|---|---|---|
| ₹50 | 1 | ₹61 | ₹0.95 |
| ₹100 | 1 | ₹69 | ₹1.10 |
| ₹200 | 1 | ₹85 | ₹1.35 |
| ₹100 | 2 | ₹91 | ₹0.75 |

If your cash collateral is below 50%, Zerodha charges ₹40 per order. Set `BROKERAGE_PER_ORDER=40` to match.

## 2. Instrument rules

- **Buying only:** bullish setup means buy a CE, bearish setup means buy a PE. Both broker adapters refuse any SELL bigger than the long quantity held, so an option can never be written by accident.
- **Expiry:** the nearest weekly contract (NIFTY expiry is Tuesday). `EXPIRY_DAY_MODE`:
  - `until` (default): no new entries after 13:00 on expiry day
  - `skip`: no trading on expiry day
  - `allow`: trade as normal
- **Strike:** ATM by default (`STRIKE_CHOICE=ITM1/OTM1` to change). Premium must be between ₹40 and ₹400, and the bid-ask spread no more than 1% of premium.
- **Lots:** 65 units per lot, read live from the instrument list. `MAX_LOTS=1` by default.
- **Square-off** at 15:10. Bought options are never held into the close, which avoids STT on exercised in-the-money options.

## 3. Market regime router

Every minute the last closed bar of NIFTY futures is labelled. Only strategies that suit that label may trade:

| Regime | Test | Allowed |
|---|---|---|
| **UP** | 5-min ADX ≥ 20, volatility not contracting (ATR ≥ 0.9× its median), at most 4 VWAP crosses in 30 min, 5-min trend up, price above VWAP | Trend group buying **CE** only; breakout group |
| **DOWN** | Mirror image | Trend group buying **PE** only; breakout group |
| **RANGE** | Not trending, and a range made of today's bars only (45-bar window ending 4 bars ago) with **at least 2 separate touches on each side**, at least 40 points and 3 ATR wide, price inside | Range group |
| **DEAD** | Neither: tight, aimless chop | Breakout group only (squeeze and opening) |
| **CHAOS** | 1-min ATR above 0.35% of NIFTY | Nothing |

Other blocks still apply in every regime: India VIX up 8% or more on the day, event windows in `data/events.json`, and the expiry-day rule.

## 4. Strategies (closed 1-minute bars; several confirmations each; opposite signals cancel)

**Trend group (needs UP for a CE, DOWN for a PE)**
- **A: VWAP momentum.** A strong-bodied candle crosses VWAP, with EMA 9/21 aligned, a volume spike, volume-weighted momentum agreeing, and room to the next level.
- **C: Trend pullback.** Price dips to EMA 9 or VWAP within the trend, then a confirmation candle breaks the previous bar.
- **D: Trend-day continuation.** NIFTY is at least 0.4% up or down on the day and breaks its 10-bar extreme with volume, without being stretched.
- **F: Previous-day high/low break and retest.** Price closed beyond yesterday's high (or low) in the last 30 bars, came back to it (within 0.3 ATR) without closing back through, then a confirmation candle closes away, on the VWAP and EMA side of the trade.

**Breakout group (any regime except CHAOS)**
- **B: 15-min opening range breakout** (09:30–11:00), with volume, RSI, close near the bar's extreme, and not chasing.
- **E: Opening gap** (09:17–09:45): gap-and-go, gap-fill, or a flat-open break of the 2-minute settle range.
- **G: Squeeze breakout.** Bollinger width was below 0.65× its median in the previous 5 bars, then a wide candle (at least 1.2 ATR) breaks the 10-bar high or low, closing in its outer 30%, with volume.

**Range group (needs RANGE)**
- **H: Range edge bounce.** Price reaches the bottom (or top) quarter of the range, then a rejection candle forms (closes beyond the prior bar, or a long wick), with RSI not stretched in the wrong direction. Stop: 0.3 ATR beyond the level.
- **I: Failed breakout trap.** In the last 1–3 bars price *closed* outside the range, and now closes back inside with a rejection candle. Trade back toward the other side. Stop: beyond the excursion's extreme.
- **J: Option-chain OI levels (live only).** Support is the strike with the most put open interest below spot; resistance is the strike with the most call open interest above spot, within ±10 strikes of the nearest expiry. Converted to futures prices using the live futures–spot gap. Trade rejection candles at those levels. Kite doesn't keep OI for expired options, so **J cannot be backtested**: judge it only through paper trading.

**Range-specific protections:**
- Range trades use the **ITM1** strike (`RANGE_STRIKE_CHOICE`) for higher delta and less time decay.
- The target must need no more than **70% of the distance to the opposite level** (`RANGE_TARGET_FRACTION`); otherwise the trade is skipped.
- Range trades are **off on expiry day** (`RANGE_ON_EXPIRY_DAY=false`).

**Stops and targets (all strategies):**
- The NIFTY invalidation level is converted to a premium stop (×0.5 delta), capped at 35% of the premium.
- The premium target is solved so the net profit after all charges equals your target.
- Exits: target, premium stop, NIFTY crossing its invalidation level, the time stop, or 15:10.

## 4b. Speed and trade management

- **Intrabar (fast) entries.** Every 3 seconds, once the current candle is at least 15 seconds old, the strategies are re-run on the forming candle. Its volume is projected to a full minute, so the volume checks compare like with like.
  - *Trade-off:* a breakout seen mid-candle can fail before the candle closes, so there are more early entries and some extra false starts.
  - *Backtest gap:* 1-minute history can't show intrabar entries, so the backtest uses candle closes only. Judge fast mode through paper trading and, later, the recorded ticks.
  - A setup can only be taken once per candle (same idempotency key), and each signal is logged once a minute.
- **Order reaction.** Zerodha's order-update messages wake the engine the moment an order fills, so it no longer polls every 0.3 s. Polling every 0.5 s stays as a backup. Entry fill timeout is 3 s and each exit attempt 2 s, with up to 5 retries at wider prices.
- **Trailing stop.** R is the distance from entry to the first stop.
  - At **+1R** the broker SL is modified up to breakeven, which is entry plus per-unit charges and slippage.
  - From +1R it trails **0.75R below the best premium**.
  - It never moves down, moves at most every 2 seconds, and never to within 2 ticks of the market.
  - Trailed exits are labelled `trail`, and a profitable trail doesn't trigger the "no re-entry after stop-loss" rule.
  - The backtest applies the same rule using each completed bar's best premium from the NEXT bar on, so no hindsight.
- **Tick recording** of every live tick (index, futures, VIX, subscribed options with bid, ask and OI) to compressed daily files, the basis for future second-level backtests.

## 5. Risk limits (identical in backtest, paper and live)

| Rule | Default |
|---|---|
| Completed trades per day | **3 max.** Failed orders don't count as trades, but count toward 12 order attempts a day, at least 5 seconds apart |
| Positions | 1 at a time; only a CE or a PE is ever held |
| Max loss per trade, daily loss, daily profit stop | **Must be set** (live mode refuses otherwise) |
| Consecutive losses | 2, then stop for the day |
| Cooldown | 15 min after a loss, 3 min after a win |
| No re-entry | Same direction after a stop-loss, that day |
| Time stop | 15 min (`MAX_HOLD_MINUTES`) |
| Averaging down, martingale, size increases | Not possible in the code |

**Gaps:** a stop-limit order can be jumped in a fast move. Losses of 1.5–2× the planned risk are possible occasionally, so size `MAX_DAILY_LOSS` with that in mind.

## 6. Execution safeguards

- An order counts as filled only on broker confirmation (status, filled quantity, average price).
- **Entry:** a marketable LIMIT order capped at the plan's price plus 2 ticks. Before sending, the engine checks again that NIFTY hasn't already broken the invalidation level and that the worst-case loss is still within limits; otherwise no order is sent. Unfilled after 6 seconds: cancelled. Partially filled: the position is the filled quantity.
- **Protective SL** rests at Zerodha right after the fill (trigger at the stop, limit 6 ticks below). If it can't be placed, the position is sold at once. If it gets cancelled or rejected later, the position is sold at once.
- The engine also exits on NIFTY invalidation, the time stop, the target, or the square-off time. Exits retry up to 5 times with a widening price. If all fail, the state becomes `EXIT_FAILED`, a critical alert is shown and it retries every 10 seconds.
- **Dashboard login:** a simple PIN (`DASHBOARD_PASSWORD`) or a hash. Sessions last 30 days and survive restarts (only a hash of each token is stored). Login locks for 15 minutes after 5 wrong tries. Switching to live still needs the PIN plus the typed phrase. Keep a PIN-protected dashboard on home Wi-Fi or Tailscale, not a public domain.
- **Idempotency:** an intent key is saved before sending and used as the order tag, so the same order is never sent twice.
- **Reconciliation** every 10 seconds. Any mismatch between broker and engine positions halts new entries.
- **Emergency stop** sells everything long, and alerts on any short position it finds (one this system did not create).
- All order activity goes to an append-only audit table.

**Known limits:**
1. The engine runs as a single process. After a crash it restarts flat, and reconciliation flags any leftover position; flatten it with Square off.
2. Kite sends roughly one price snapshot per second. Decisions are as fast as that data, not faster.

## 7. Backtest status

**No results on real data yet**, because my workspace can't reach Zerodha. The pipeline has been checked on synthetic data:

- **Pure random walk** (no edge, volatility fairly priced): loses every time, as it should. This is a unit test, so it guards against the backtester being too optimistic.
- **₹1 target, relaxed filters:** 87% win rate, still a net loss.

**Modelling caveat:** Kite doesn't provide historical prices for expired weekly options, so premiums are modelled with Black-Scholes, using India VIX as the volatility and adding spread and slippage. The model doesn't capture intraday volatility crush, real order-book depth or expiry-day pricing quirks. Paper trading on live Kite quotes is the real test.

With the old ₹1 target, a synthetic run of A–I produced **zero trades**. With the 1.5× risk target, it produced 167 trades over 120 simulated days. The most common remaining rejections are "no re-entry after stop-loss" and "1 lot risks more than the per-trade limit" (raise `MAX_LOSS_PER_TRADE` or accept fewer trades).

**Deployment gate**, per strategy, out-of-sample:

- at least 200 trades
- profit factor of at least 1.2
- the 95% confidence interval of net expectancy entirely above ₹0
- no more than 12 consecutive losses

Passing only qualifies a strategy for **paper forward testing**.

## 8. Before setting `LIVE_TRADING_ALLOWED=true`

- [ ] Walk-forward on at least 12 months of real data: at least one strategy passes the gate
- [ ] At least 6–8 weeks of paper trading on live Kite quotes: results within the backtest range. Real spreads and slippage measured
- [ ] `ENABLED_STRATEGIES` limited to the strategies that passed. `TARGET_RR` (1.0 / 1.5 / 2.0) chosen from evidence
- [ ] `MAX_LOTS=1` and limits you can lose comfortably
- [ ] `data/events.json` kept current
- [ ] Static IP whitelisted. Zerodha has confirmed automated orders from your personal app are acceptable. `ALGO_ID` set if they give you one
- [ ] Failure drills done: kill the app mid-trade, pull the network, emergency stop
- [ ] Charge rates checked against zerodha.com/charges
- [ ] You accept that most option buyers lose money, and that nothing here guarantees profit
