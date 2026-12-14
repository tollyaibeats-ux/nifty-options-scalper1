"""Event-driven 1-minute backtester for BUYING NIFTY weekly options (strategies
routed by market regime: trend / breakout / range), plus
walk-forward validation and the deployment gate.

Option prices are NOT available historically from Kite for expired weekly
contracts, so premiums are MODELLED with Black-Scholes from the underlying
price, the real weekly expiry schedule (Tuesday) and an implied volatility
taken from India VIX (if supplied) – plus a bid-ask spread and slippage.
This captures delta, gamma, time decay and IV level, but not intraday IV
moves or real order-book depth.  Treat results as a filter for bad ideas,
then confirm with paper trading on live Kite quotes.

Execution model (pessimistic):
* signal on a CLOSED bar; entry at the NEXT bar's open (+ half spread + slippage)
* premium stop fills at stop − 2×slippage; target only if traded THROUGH by a tick
* stop assumed before target when both are touched in one bar
* exits also on underlying invalidation, the time stop, and square-off
* trailing stop: after a bar closes, its best premium can lift the stop (breakeven at +1R, then
  trail); the new stop only applies from the NEXT bar, so no same-bar hindsight
* full Zerodha option charges; same RiskManager as live
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from typing import Optional

import numpy as np
import pandas as pd

from .charges import net_pnl, net_pnl_legs
from .config import Settings
from .filters import (OptionQuote, PlanContext, breakeven_price, build_option_plan, compute_target, event_block,
                      expiry_block, lock_stop, routed_scan, trail_stop)
from .indicators import build_features
from .models import Side, TradeRecord
from .options import (OptionContract, bs_price, option_type_for, pick_strike, round_tick, weekly_expiry_for,
                      years_to_expiry)
from .risk import RiskManager
from .strategies import GROUPS


@dataclass
class BacktestResult:
    trades: list[TradeRecord]
    rejections: dict[str, int] = field(default_factory=dict)
    signals: int = 0

    def metrics(self) -> dict:
        return compute_metrics(self.trades)


def _reason_key(r: str) -> str:
    import re
    r = re.sub(r"\s*\(.*?\)", "", r)
    r = re.sub(r"(?<![\w])[₹+-]?\d[\d.,]*(%|×|x)?(?![\w])", "", r)
    return re.sub(r"\s+", " ", r).strip()


def _iv_series(vix: Optional[pd.DataFrame], index: pd.DatetimeIndex, default_iv: float) -> np.ndarray:
    if vix is None or vix.empty:
        return np.full(len(index), default_iv)
    v = vix["close"].sort_index()
    aligned = v.reindex(v.index.union(index)).ffill().reindex(index)
    return (aligned.fillna(default_iv * 100) / 100).to_numpy()


def run_backtest(df: pd.DataFrame, s: Settings, vix: Optional[pd.DataFrame] = None, ctx: Optional[dict] = None,
                 features: Optional[pd.DataFrame] = None, events: Optional[list[dict]] = None,
                 holidays: Optional[set[date]] = None, default_iv: float = 0.13) -> BacktestResult:
    ctx = dict(ctx or {})
    ctx.setdefault("allow_short", True)            # "short" signal = buy a PUT
    ctx.setdefault("min_rs", 0.004)
    ctx.setdefault("open_settle_minutes", s.open_settle_minutes)
    ctx.setdefault("open_window_end", s.open_window_end)
    ctx.setdefault("gap_min_pct", s.gap_min_pct)
    f = features if features is not None else build_features(df, s.open_settle_minutes)
    if len(f) < 50:
        return BacktestResult([])
    rows = list(f.itertuples())
    ivs = _iv_series(vix, f.index, default_iv)
    events = events or []
    risk = RiskManager(s)
    tick = s.tick_size
    slip = s.slippage_ticks_per_side * tick
    half = s.assumed_spread / 2
    trades: list[TradeRecord] = []
    rej: dict[str, int] = {}
    n_sig = 0
    pos = None
    pending = None                  # signal waiting for a pullback (PULLBACK_ATR)
    soft = s.stop_on_close and s.stop_basis != "nifty"      # first premium stop judged on candle closes
    use_und = s.stop_basis != "premium"                     # NIFTY invalidation level is a stop

    def prem(spot, ts, strike, typ, iv, expiry):
        t = years_to_expiry(ts.to_pydatetime(), expiry)
        return max(tick, bs_price(spot, strike, t, iv, typ))

    def bump(k):
        rej[k] = rej.get(k, 0) + 1

    def quote(spot, ts, strike, typ, iv, expiry):
        mid = prem(spot, ts, strike, typ, iv, expiry)
        c = OptionContract(f"NIFTY{expiry:%y%m%d}{int(strike)}{typ}", 0, expiry, strike, typ, s.lot_size, tick)
        return OptionQuote(c, round_tick(mid, tick), round_tick(mid - half, tick), round_tick(mid + half, tick), 0.0)

    def open_pos(plan, sig, entry, fill_ts, entry_k, strike, typ, expiry):
        stop = round_tick(entry - (plan.entry_est - plan.stop), tick)
        hard = round_tick(entry - (plan.entry_est - plan.hard_stop), tick) if plan.hard_stop else stop
        lots = max(1, plan.qty // plan.lot_size)
        split = round_tick(entry + s.split_at_points, tick) if (s.split_at_points > 0 and lots >= 2) else None
        return dict(symbol=plan.symbol, strategy=sig.strategy, dir=sig.side, typ=typ, strike=strike, expiry=expiry,
                    qty=plan.qty, orig_qty=plan.qty, lot_size=plan.lot_size, legs=[], entry=entry,
                    entry_time=fill_ts.to_pydatetime(), entry_ts=fill_ts, entry_k=entry_k, stop=stop, hard=hard,
                    initial_stop=stop, initial_hard=hard, target=compute_target(entry, stop, plan.qty, plan.lot_size, s),
                    und_stop=plan.underlying_stop, peak=entry, be=breakeven_price(entry, plan.qty, s), split=split)

    def close_pos(t, exit_px, why):
        nonlocal pos
        exit_px = round_tick(exit_px, tick)
        legs = pos["legs"] + [(pos["qty"], exit_px)]
        net, ch = net_pnl_legs(pos["entry"], legs, s.brokerage_per_order)
        q = pos["orig_qty"]
        avg = sum(a * b for a, b in legs) / q
        trades.append(TradeRecord(pos["symbol"], pos["strategy"], pos["typ"], q, pos["entry_time"], pos["entry"],
                                  t.to_pydatetime(), round(avg, 2), why, round((avg - pos["entry"]) * q, 2),
                                  round(ch.total, 2), round(net, 2), pos["initial_stop"], pos["target"], "backtest"))
        risk.on_trade_closed(t.to_pydatetime(), net, "NIFTY", pos["dir"].value, why)
        pos = None

    def stop_why():
        if pos["hard"] <= pos["initial_hard"] + 1e-9:
            return "stop"
        return "lock" if (s.lock_steps or pos["legs"]) else "trail"

    for k, r in enumerate(rows):
        t = r.Index
        now_close = (t + timedelta(minutes=1)).to_pydatetime()
        risk.new_day(t.date())

        # ------------------------------------------------ manage open position
        if pos is not None:
            if k < pos["entry_k"]:
                continue
            bull = pos["dir"] is Side.BUY
            P = lambda spot, ts=t: prem(spot, ts, pos["strike"], pos["typ"], ivs[k], pos["expiry"])
            p_open = P(r.open)
            p_hi = P(r.high if bull else r.low)
            p_lo = P(r.low if bull else r.high)
            p_close = P(r.close)
            und_beyond = lambda x: (x <= pos["und_stop"]) if bull else (x >= pos["und_stop"])
            und_touch = use_und and not s.stop_on_close and und_beyond(r.low if bull else r.high)
            exit_px, why = None, ""
            if t.time() >= s.square_off or t.date() != pos["entry_time"].date():
                exit_px, why = p_open - half - slip, "square_off"
            elif p_lo <= pos["hard"] or und_touch:
                level = max(pos["hard"], P(pos["und_stop"])) if und_touch else pos["hard"]
                exit_px = min(p_open, level) - half - 2 * slip            # gap through -> fill at the open
                why = stop_why()
            else:
                if pos["split"] is not None and p_hi >= pos["split"] + tick:
                    hq = (pos["qty"] // pos["lot_size"] // 2) * pos["lot_size"]
                    pos["legs"].append((hq, pos["split"]))
                    pos["qty"] -= hq
                    pos["split"] = None
                    pos["hard"] = max(pos["hard"], pos["be"])   # rest can no longer turn into a loss
                    pos["stop"] = max(pos["stop"], pos["be"])
                mins = (t - pos["entry_ts"]).total_seconds() / 60
                if p_hi >= pos["target"] + tick:
                    exit_px, why = pos["target"], "target"
                elif use_und and s.stop_on_close and und_beyond(r.close):
                    exit_px, why = p_close - half - slip, "stop"
                elif soft and p_close <= pos["stop"]:
                    exit_px, why = p_close - half - slip, stop_why()
                elif (s.scratch_minutes and mins + 1 >= s.scratch_minutes
                      and max(pos["peak"], p_hi) < pos["entry"] + s.scratch_points):
                    exit_px, why = p_close - half - slip, "scratch"
                elif mins >= s.max_hold_minutes:
                    exit_px, why = p_close - half - slip, "time_stop"
            if exit_px is not None:
                close_pos(t, exit_px, why)
            else:
                # stop moves use THIS bar for the NEXT bar (never same-bar hindsight)
                pos["peak"] = max(pos["peak"], p_hi)
                new = trail_stop(pos["entry"], pos["initial_stop"], pos["stop"], pos["peak"], pos["be"], s)
                ref = p_close if s.stop_on_close else pos["peak"]
                new = lock_stop(pos["entry"], ref, new, pos["be"], s)
                if new > pos["stop"] + 1e-9:   # the stop really moved up (trail / lock)
                    pos["stop"] = new
                    pos["hard"] = max(pos["hard"], new)   # profit protection always rests at the broker (touch)
            continue

        # ------------------------------------------------ waiting for a pullback entry
        if pending is not None:
            sig = pending["sig"]
            bull = sig.side is Side.BUY
            if t.date() != pending["day"] or k > pending["until"]:
                bump("no pullback")
                pending = None
            else:
                reached = (r.low <= pending["level"]) if bull else (r.high >= pending["level"])
                broke = (r.low <= sig.stop) if bull else (r.high >= sig.stop)
                if broke:
                    bump("pullback broke the stop")
                    pending = None
                elif reached:
                    fill = min(r.open, pending["level"]) if bull else max(r.open, pending["level"])
                    pending_ = pending
                    pending = None
                    ok, why = risk.can_enter(t.to_pydatetime(), "NIFTY", sig.side.value)
                    if not ok:
                        continue
                    sig2 = replace(sig, ref_price=float(fill))
                    q = quote(fill, t, pending_["strike"], pending_["typ"], ivs[k], pending_["expiry"])
                    plan, reasons = build_option_plan(sig2, q, s, PlanContext(10 ** 12, True, 0.0))
                    if not plan:
                        for x in reasons:
                            bump(_reason_key(x))
                        continue
                    risk.record_order_attempt(t.to_pydatetime())
                    pos = open_pos(plan, sig2, plan.entry_est, t, k + 1, pending_["strike"], pending_["typ"],
                                   pending_["expiry"])
                    risk.on_entry_filled()
                    # same-bar crash after the fill: the broker stop would have triggered
                    p_lo = prem(r.low if bull else r.high, t, pos["strike"], pos["typ"], ivs[k], pos["expiry"])
                    if p_lo <= pos["hard"]:
                        close_pos(t, pos["hard"] - half - 2 * slip, "stop")
                continue
            if pending is not None:
                continue

        # ------------------------------------------------ look for an entry at this bar's close
        if k + 1 >= len(rows):
            break
        ok, why = risk.can_enter(now_close)
        if not ok:
            continue
        expiry = weekly_expiry_for(t.date(), holidays=holidays)
        blk = event_block(now_close, events) or expiry_block(now_close, expiry, s)
        if blk:
            continue
        sig, regime, _, conflict = routed_scan(rows, k, "NIFTY", s, ctx)
        if conflict:
            bump(conflict)
        if not sig:
            continue
        n_sig += 1
        ok, why = risk.can_enter(now_close, "NIFTY", sig.side.value)
        if not ok:
            bump(why.split(" until")[0])
            continue
        if GROUPS.get(sig.strategy) == "range" and t.date() == expiry and not s.range_on_expiry_day:
            bump("range trade on expiry day")
            continue
        typ = option_type_for(sig.side)
        choice = s.range_strike_choice if GROUPS.get(sig.strategy) == "range" else s.strike_choice
        strike = pick_strike(r.close, sig.side, s.strike_step, choice)
        q = quote(r.close, t + timedelta(minutes=1), strike, typ, ivs[k], expiry)
        plan, reasons = build_option_plan(sig, q, s, PlanContext(10 ** 12, True, 0.0))
        if not plan:
            for x in reasons:
                bump(_reason_key(x))
            continue
        if s.pullback_atr > 0:
            level = r.close - sig.side.sign * s.pullback_atr * sig.atr
            pending = dict(sig=sig, level=level, until=k + s.pullback_bars, day=t.date(), strike=strike, typ=typ,
                           expiry=expiry)
            continue
        risk.record_order_attempt(now_close)
        nxt = rows[k + 1]
        if nxt.Index.date() != t.date():
            continue
        if ((nxt.open - plan.underlying_stop) * sig.side.sign) <= 0:
            bump("gapped through stop")
            continue
        entry = round_tick(prem(nxt.open, nxt.Index, strike, typ, ivs[k + 1], expiry) + half + slip, tick)
        # keep the planned premium DISTANCES to stop/target, re-anchored on the actual fill
        pos = open_pos(plan, sig, entry, nxt.Index, k + 1, strike, typ, expiry)
        risk.on_entry_filled()

    return BacktestResult(trades, rej, n_sig)


# ----------------------------------------------------------------------------- metrics

def compute_metrics(trades: list[TradeRecord], n_boot: int = 2000, seed: int = 7) -> dict:
    n = len(trades)
    if n == 0:
        return {"trades": 0}
    net = np.array([t.net_pnl for t in trades])
    wins, losses = net[net > 0], net[net <= 0]
    eq = np.cumsum(net)
    dd = np.maximum.accumulate(np.concatenate([[0], eq]))[1:] - eq
    streak = mx = 0
    for x in net:
        streak = streak + 1 if x <= 0 else 0
        mx = max(mx, streak)
    rng = np.random.default_rng(seed)
    boots = rng.choice(net, size=(n_boot, n), replace=True).mean(axis=1)
    sd = net.std(ddof=1) if n > 1 else 0.0
    monthly: dict[str, float] = {}
    by_strat: dict[str, dict] = {}
    exits: dict[str, int] = {}
    for t in trades:
        k = t.exit_time.strftime("%Y-%m")
        monthly[k] = round(monthly.get(k, 0) + t.net_pnl, 2)
        b = by_strat.setdefault(t.strategy, {"trades": 0, "net": 0.0, "wins": 0})
        b["trades"] += 1
        b["net"] = round(b["net"] + t.net_pnl, 2)
        b["wins"] += t.net_pnl > 0
        exits[t.exit_reason] = exits.get(t.exit_reason, 0) + 1
    gl = -losses.sum()
    return _py({
        "trades": n,
        "win_rate": round(len(wins) / n, 4),
        "profit_factor": round(wins.sum() / gl, 3) if gl > 0 else None,
        "net_total": round(net.sum(), 2),
        "expectancy": round(net.mean(), 3),
        "expectancy_ci95": [round(float(np.percentile(boots, 2.5)), 3), round(float(np.percentile(boots, 97.5)), 3)],
        "t_stat": round(net.mean() / (sd / math.sqrt(n)), 2) if sd > 0 else None,
        "avg_win": round(wins.mean(), 2) if len(wins) else 0,
        "avg_loss": round(losses.mean(), 2) if len(losses) else 0,
        "reward_risk_realised": round(wins.mean() / -losses.mean(), 3) if len(wins) and len(losses) and losses.mean() < 0 else None,
        "max_drawdown": round(float(dd.max()), 2),
        "max_consecutive_losses": int(mx),
        "total_charges": round(sum(t.charges for t in trades), 2),
        "exit_reasons": exits,
        "monthly": monthly,
        "by_strategy": by_strat,
    })


def _py(o):
    if isinstance(o, dict):
        return {k: _py(v) for k, v in o.items()}
    if isinstance(o, (list, tuple)):
        return [_py(v) for v in o]
    if isinstance(o, np.generic):
        return o.item()
    return o


@dataclass
class DeploymentGate:
    min_trades: int = 200
    min_profit_factor: float = 1.2
    require_ci_above_zero: bool = True
    max_consecutive_losses: int = 12


def verdict(m: dict, g: DeploymentGate = DeploymentGate()) -> tuple[bool, list[str]]:
    fails = []
    if m.get("trades", 0) < g.min_trades:
        return False, [f"only {m.get('trades', 0)} out-of-sample trades (< {g.min_trades})"]
    if (m.get("profit_factor") or 0) < g.min_profit_factor:
        fails.append(f"profit factor {m.get('profit_factor')} < {g.min_profit_factor}")
    if m["expectancy"] <= 0:
        fails.append(f"net expectancy {m['expectancy']} ≤ 0")
    if g.require_ci_above_zero and m["expectancy_ci95"][0] <= 0:
        fails.append("95% CI of expectancy includes zero (edge not statistically established)")
    if m["max_consecutive_losses"] > g.max_consecutive_losses:
        fails.append(f"{m['max_consecutive_losses']} consecutive losses")
    return not fails, fails


# ----------------------------------------------------------------------------- walk-forward

PARAM_GRID = [  # small grid re-chosen on every training window
    {"ctx": {"rvol_a": 1.5, "rvol_b": 2.0, "min_rs": 0.004}, "set": {"min_reward_risk": 1.0, "min_adx": 20}},
    {"ctx": {"rvol_a": 2.0, "rvol_b": 2.5, "min_rs": 0.006}, "set": {"min_reward_risk": 1.0, "min_adx": 25}},
    {"ctx": {"rvol_a": 1.5, "rvol_b": 2.0, "min_rs": 0.004}, "set": {"min_reward_risk": 1.5, "min_adx": 20}},
    {"ctx": {"rvol_a": 2.0, "rvol_b": 2.5, "min_rs": 0.006}, "set": {"min_reward_risk": 1.5, "min_adx": 25}},
]


def walk_forward(df: pd.DataFrame, s: Settings, strategy: str, train_days: int = 60, test_days: int = 20,
                 vix: Optional[pd.DataFrame] = None, events: Optional[list] = None,
                 features: Optional[pd.DataFrame] = None) -> dict:
    """Rolling walk-forward: choose params on the train window, trade the unseen test window."""
    # causal features: computing once == recomputing per window
    feats = features if features is not None else build_features(df, s.open_settle_minutes)
    days = sorted(set(feats.index.date))
    oos: list[TradeRecord] = []
    folds = []
    start = train_days
    while start < len(days):
        train, test = days[start - train_days:start], days[start:start + test_days]
        tr_mask = np.isin(feats.index.date, train)
        best, best_score = PARAM_GRID[0], -1e18
        for p in PARAM_GRID:
            ss = s.model_copy(update={"enabled_strategies": [strategy], **p["set"]})
            m = run_backtest(df, ss, vix, p["ctx"], features=feats[tr_mask], events=events).metrics()
            score = m.get("expectancy", -1e9) if m.get("trades", 0) >= 15 else -1e9
            if score > best_score:
                best, best_score = p, score
        ss = s.model_copy(update={"enabled_strategies": [strategy], **best["set"]})
        te_mask = np.isin(feats.index.date, test)
        r = run_backtest(df, ss, vix, best["ctx"], features=feats[te_mask], events=events)
        oos.extend(r.trades)
        folds.append({"test_start": str(test[0]), "test_end": str(test[-1]), "params": best,
                      "trades": len(r.trades), "net": round(sum(t.net_pnl for t in r.trades), 2)})
        start += test_days
    m = compute_metrics(oos)
    ok, fails = verdict(m)
    return {"strategy": strategy, "folds": folds, "oos_metrics": m, "eligible_for_forward_test": ok,
            "gate_failures": fails, "oos_trades": oos}


# ----------------------------------------------------------------------------- synthetic data (tests / demo only)

def synthetic_day_bars(day: date, start_price: float, seed: int, drift: float = 0.0, vol: float = 0.0005,
                       with_volume: bool = True) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    idx = pd.date_range(pd.Timestamp(day).tz_localize("Asia/Kolkata") + pd.Timedelta(hours=9, minutes=15),
                        periods=375, freq="1min")
    rets = rng.normal(drift, vol, len(idx))
    regime = np.sign(rng.normal()) * rng.uniform(0, 0.00025)
    rets[30:150] += regime
    gap = rng.normal(0, 0.004)
    first = start_price * (1 + gap)
    close = first * np.exp(np.cumsum(rets))
    open_ = np.concatenate([[first], close[:-1]])
    wig = np.abs(rng.normal(0, vol * 0.6, len(idx))) * close
    high = np.maximum(open_, close) + wig
    low = np.minimum(open_, close) - wig
    u = np.linspace(-1, 1, len(idx))
    volume = (rng.lognormal(9.0, 0.5, len(idx)) * (1 + 2.5 * u ** 2)).astype(int) if with_volume else np.zeros(len(idx), int)
    return pd.DataFrame({"open": open_, "high": high, "low": low, "close": close, "volume": volume}, index=idx).round(2)


def synthetic_nifty(days: int, seed: int = 1, start: date = date(2026, 1, 5), price: float = 24000.0) -> pd.DataFrame:
    frames = []
    for k, d in enumerate(pd.bdate_range(start, periods=days)):
        df = synthetic_day_bars(d.date(), price, seed * 10_000 + k)
        frames.append(df)
        price = float(df["close"].iloc[-1])
    return pd.concat(frames)
