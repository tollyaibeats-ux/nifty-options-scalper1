"""Pre-trade validation for NIFTY option BUYING.

1. ``regime_check``  – is the market trending/expanding (not sideways, not chaotic)?
2. ``build_option_plan`` – choose lots, premium stop and target, and verify the
   trade is worth taking after all costs.  Every rejection reason is reported.
"""
from __future__ import annotations

import json
import math
from dataclasses import dataclass
from datetime import date, datetime, time
from pathlib import Path
from typing import Optional

from .charges import net_pnl, target_price_for_net
from .config import Settings
from .models import Side, Signal, TradePlan
from .options import OptionContract, round_tick


def _nan(x) -> bool:
    return x is None or (isinstance(x, float) and math.isnan(x))


REGIMES = ("UP", "DOWN", "RANGE", "DEAD", "CHAOS")


def range_ctx(s: Settings) -> dict:
    return {"min_touches": s.range_min_touches, "min_range_points": s.range_min_points}


def classify_regime(row, s: Settings) -> tuple[str, list[str]]:
    """Label the market on the last closed bar:

    UP / DOWN : trending (5m ADX high, 5m trend aligned, volatility not contracting, not choppy)
    RANGE     : a clear two-level range (≥2 touches each side, wide enough to pay costs)
    DEAD      : neither – tight, aimless chop (no trend or range trades)
    CHAOS     : 1m ATR too large – news spike / panic (no trades at all)
    """
    from .strategies import valid_range
    if not _nan(row.atr) and row.atr / row.close * 100 > s.max_atr_pct:
        return "CHAOS", [f"market chaotic (1m ATR {row.atr / row.close * 100:.2f}%)"]
    why = []
    adx_v = None if _nan(row.h_adx) else row.h_adx
    if adx_v is None or adx_v < s.min_adx:
        why.append(f"5m ADX {0 if adx_v is None else adx_v:.0f} < {s.min_adx:.0f}")
    if not _nan(row.atr_exp) and row.atr_exp < s.min_atr_expansion:
        why.append(f"volatility contracting ({row.atr_exp:.2f}x)")
    if not _nan(row.vwap_x) and row.vwap_x > s.max_vwap_crosses:
        why.append(f"{int(row.vwap_x)} VWAP crosses in 30m")
    if not why:
        if row.h_trend == 1 and row.close > row.vwap:
            return "UP", []
        if row.h_trend == -1 and row.close < row.vwap:
            return "DOWN", []
        why.append("5m trend not aligned with VWAP")
    if valid_range(row, range_ctx(s)):
        return "RANGE", []
    why.append("no clear two-level range")
    return "DEAD", why


def strategy_allowed(strategy: str, side: Side, regime: str, s: Settings) -> str:
    """'' if this strategy/direction may trade in this regime, else the reason."""
    from .strategies import GROUPS
    if not s.regime_filter:
        return ""
    if regime == "CHAOS":
        return "market chaotic"
    g = GROUPS.get(strategy, "trend")
    if g == "breakout":
        return ""
    if g == "trend":
        if (regime, side) in (("UP", Side.BUY), ("DOWN", Side.SELL)):
            return ""
        return f"{strategy} needs a {'up' if side is Side.BUY else 'down'}trend (market: {regime})"
    if g == "range":
        return "" if regime == "RANGE" else f"{strategy} needs a range (market: {regime})"
    if g == "level":
        if regime == "RANGE" or (regime, side) in (("UP", Side.BUY), ("DOWN", Side.SELL)):
            return ""
        return f"{strategy} trades with the trend or inside a range (market: {regime})"
    return ""


def routed_scan(rows: list, i: int, symbol: str, s: Settings, ctx: dict):
    """Classify the market, run only the strategies allowed in that regime, and resolve
    conflicts.  Returns (signal or None, regime, regime_reasons, note)."""
    from .strategies import STRATEGIES, GROUPS
    row = rows[i]
    regime, why = classify_regime(row, s)
    ctx = {**range_ctx(s), **ctx}
    sigs = []
    for k in s.enabled_strategies:
        if s.regime_filter:
            g = GROUPS.get(k, "trend")
            if regime == "CHAOS" or (g == "range" and regime != "RANGE") or (g == "trend" and regime not in ("UP", "DOWN")) \
                    or (g == "level" and regime not in ("UP", "DOWN", "RANGE")):
                continue
        sig = STRATEGIES[k](rows, i, symbol, ctx)
        if sig is not None and not strategy_allowed(k, sig.side, regime, s):
            sigs.append(sig)
    if not sigs:
        return None, regime, why, ""
    if len({x.side for x in sigs}) > 1:
        return None, regime, why, "contradictory signals"
    return max(sigs, key=lambda x: x.score), regime, why, ""


def regime_check(row, s: Settings, strategy: str, side: Side = Side.BUY) -> list[str]:
    """Back-compat helper: reasons this strategy/direction may not trade now (empty = OK)."""
    regime, why = classify_regime(row, s)
    r = strategy_allowed(strategy, side, regime, s)
    return [r] if r else []


def load_events(path: str) -> list[dict]:
    """events.json: [{"date": "2026-12-05", "start": "09:15", "end": "11:00", "name": "RBI policy"}, ...]"""
    p = Path(path)
    if not p.exists():
        return []
    try:
        return json.loads(p.read_text())
    except Exception:
        return []


def event_block(now: datetime, events: list[dict]) -> str:
    d = now.date().isoformat()
    t = now.strftime("%H:%M")
    for e in events:
        if e.get("date") == d and e.get("start", "00:00") <= t <= e.get("end", "23:59"):
            return f"event window: {e.get('name', 'scheduled event')}"
    return ""


def expiry_block(now: datetime, expiry: Optional[date], s: Settings) -> str:
    if expiry is None:
        return "no weekly expiry found"
    if now.date() != expiry:
        return ""
    if s.expiry_day_mode == "skip":
        return "expiry day (EXPIRY_DAY_MODE=skip)"
    if s.expiry_day_mode == "until" and now.time() > s.expiry_day_last_entry:
        return f"expiry day after {s.expiry_day_last_entry:%H:%M}"
    return ""


@dataclass
class OptionQuote:
    contract: OptionContract
    ltp: float
    bid: Optional[float]
    ask: Optional[float]
    data_age_sec: float


@dataclass
class PlanContext:
    available_cash: float
    broker_ok: bool
    underlying_data_age: float


def build_option_plan(sig: Signal, q: OptionQuote, s: Settings, m: PlanContext) -> tuple[Optional[TradePlan], list[str]]:
    reasons: list[str] = []
    tick = q.contract.tick_size or s.tick_size
    slip = s.slippage_ticks_per_side * tick
    lot = q.contract.lot_size or s.lot_size

    if not m.broker_ok:
        reasons.append("broker connection unhealthy")
    if max(m.underlying_data_age, q.data_age_sec) > s.max_data_age_sec:
        reasons.append("market data stale")
    if None in (s.max_loss_per_trade, s.max_position_value):
        reasons.append("risk limits not configured")
    if not (s.min_premium <= q.ltp <= s.max_premium):
        reasons.append(f"premium out of range ({q.ltp:.2f}; allowed {s.min_premium:.0f}-{s.max_premium:.0f})")
    if q.bid and q.ask:
        spread = q.ask - q.bid
        if spread / q.ltp * 100 > s.max_opt_spread_pct:
            reasons.append(f"option spread too wide ({spread:.2f})")
        entry = q.ask + slip
    else:
        entry = q.ltp + s.assumed_spread / 2 + slip
    if reasons:
        return None, reasons
    entry = round_tick(entry, tick)

    # --- stop: map the underlying stop distance into premium via delta, capped as % of premium
    und_dist = (sig.ref_price - sig.stop) * sig.side.sign
    if und_dist <= 0:
        return None, ["invalid underlying stop"]
    # a stop inside normal 1-minute noise gets hit by wiggles, not by the idea failing:
    # widen it to MIN_STOP_ATR (sizing below then shrinks lots to keep the ₹ risk limit)
    und_stop = sig.stop
    if und_dist < s.min_stop_atr * sig.atr:
        und_dist = s.min_stop_atr * sig.atr
        und_stop = round(sig.ref_price - sig.side.sign * und_dist, 2)
    if und_dist > s.max_stop_atr * sig.atr:
        return None, [f"stop too wide ({und_dist:.1f} pts > {s.max_stop_atr}×ATR)"]
    prem_dist = max(s.delta_est * und_dist, 4 * tick)
    if s.stop_points > 0:
        prem_dist = s.stop_points                  # fixed premium stop chosen by the user
    if prem_dist > entry * s.max_premium_stop_pct / 100:
        return None, [f"premium stop {prem_dist:.1f} > {s.max_premium_stop_pct:.0f}% of premium"]
    stop = round_tick(entry - prem_dist, tick)
    hard = 0.0
    if s.soft_first_stop():
        # the first stop is judged on candle closes; a wider resting broker stop guards against crashes
        hard_dist = max(s.backup_stop_points, prem_dist) if s.backup_stop_points > 0 else prem_dist
        if hard_dist >= entry - tick:
            return None, [f"backup stop {hard_dist:.0f} pts ≥ premium"]
        hard = round_tick(entry - hard_dist, tick)
    stop_fill = (hard or stop) - 2 * slip            # size on the WORST case: the broker stop

    # --- size in whole lots
    def risk_for(lots: int) -> float:
        return -net_pnl(entry, stop_fill, lots * lot, 0.0, s.brokerage_per_order)[0]
    lots = min(s.max_lots,
               math.floor(s.max_position_value / (entry * lot)),
               math.floor(m.available_cash * s.capital_utilisation / (entry * lot)))
    while lots > 0 and risk_for(lots) > s.max_loss_per_trade:
        lots -= 1
    if lots < 1:
        need = risk_for(1)
        return None, [f"1 lot risks ₹{need:.0f} > max loss ₹{s.max_loss_per_trade:.0f}"
                      if entry * lot <= s.max_position_value else
                      f"1 lot costs ₹{entry*lot:.0f} > max position ₹{s.max_position_value:.0f}"]
    qty = lots * lot

    target = compute_target(entry, stop, qty, lot, s)
    reward, ch = net_pnl(entry, target, qty, slip, s.brokerage_per_order)
    risk = risk_for(lots)
    need_pts = (target - entry) / s.delta_est
    if s.let_winners_run:
        pass   # the "target" is only a far profit cap; the trailing stop decides the exit
    elif (target - entry) > s.delta_est * s.max_target_atr * sig.atr:
        reasons.append(f"target unrealistic (needs {need_pts:.0f} index pts)")
    if sig.room is not None and not s.let_winners_run and need_pts > s.range_target_fraction * sig.room:
        reasons.append(f"target beyond range (needs {need_pts:.0f} pts, room {sig.room:.0f})")
    rr = reward / risk if risk > 0 else 0
    if rr < s.min_reward_risk:
        reasons.append(f"reward:risk {rr:.2f} below {s.min_reward_risk}")
    if reasons:
        return None, reasons
    return TradePlan(signal=sig, qty=qty, entry_est=entry, stop=stop, target=target, est_charges=ch.total,
                     est_risk=risk, est_reward=reward, symbol=q.contract.tradingsymbol, lots=lots, lot_size=lot,
                     underlying_stop=und_stop, opt_type=q.contract.opt_type, strike=q.contract.strike,
                     expiry=q.contract.expiry, hard_stop=hard), []


def compute_target(entry: float, stop: float, qty: int, lot: int, s: Settings) -> float:
    """Premium target for the configured mode (all amounts NET of charges + slippage).

    risk_multiple : net reward = TARGET_RR × net loss if the stop is hit
    per_share     : net reward = TARGET_AMOUNT × units
    total_net     : net reward = TARGET_AMOUNT for the whole trade
    """
    tick = s.tick_size
    slip = s.slippage_ticks_per_side * tick
    if s.let_winners_run:
        return round(entry + s.winner_cap_r * (entry - stop), 2)     # far cap; the trailing stop decides
    if s.target_points > 0:
        return round(entry + s.target_points, 2)                      # fixed points target chosen by the user
    if s.target_mode.value == "risk_multiple":
        risk = -net_pnl(entry, stop - 2 * slip, qty, 0.0, s.brokerage_per_order)[0]
        return target_price_for_net(entry, qty, lot, "total_net", s.target_rr * max(risk, 0.0), slip, tick,
                                    s.brokerage_per_order)
    return target_price_for_net(entry, qty, lot, s.target_mode.value, s.target_amount, slip, tick,
                                s.brokerage_per_order)


def breakeven_price(entry: float, qty: int, s: Settings) -> float:
    """Premium at which selling nets ~₹0 after charges and slippage (rounded UP to a tick)."""
    tick = s.tick_size
    slip = s.slippage_ticks_per_side * tick
    ch = net_pnl(entry, entry, qty, slip, s.brokerage_per_order)[1].total
    return round(math.ceil((entry + ch / qty) / tick - 1e-9) * tick, 2)


def trail_stop(entry: float, initial_stop: float, current_stop: float, peak: float, be_price: float,
               s: Settings) -> float:
    """New premium stop given the best premium seen so far. Never moves the stop down.

    * peak ≥ entry + BREAKEVEN_AT_R × R  -> stop at least at breakeven (entry + charges)
    * peak ≥ entry + TRAIL_START_R × R   -> stop at least peak − TRAIL_GAP_R × R
    """
    if not s.trail_enabled:
        return current_stop
    if s.trail_start_points > 0:          # points mode (fixed-points setups)
        new = current_stop
        if peak - entry >= s.trail_start_points - 1e-9:
            new = max(new, peak - s.trail_gap_points)
        tick = s.tick_size
        return round(math.floor(new / tick + 1e-9) * tick, 2)
    r = entry - initial_stop
    if r <= 0:
        return current_stop
    new = current_stop
    if peak - entry >= s.breakeven_at_r * r:
        new = max(new, be_price)
    if peak - entry >= s.trail_start_r * r:
        new = max(new, peak - s.trail_gap_r * r)
    tick = s.tick_size
    return round(math.floor(new / tick + 1e-9) * tick, 2)


def lock_stop(entry: float, ref: float, current_stop: float, be_price: float, s: Settings) -> float:
    """Profit locks (LOCK_STEPS): once ``ref`` (best or closing premium) is X points above the entry,
    the stop goes to entry + Y (Y ≤ 0 means the breakeven price incl. charges). Never moves the stop down."""
    new = current_stop
    for pts, keep in s.locks():
        if ref - entry >= pts - 1e-9:
            new = max(new, be_price if keep <= 0 else entry + keep)
    tick = s.tick_size
    return round(math.floor(new / tick + 1e-9) * tick, 2)


def breakeven_win_rate(plan: TradePlan) -> float:
    return plan.est_risk / (plan.est_risk + plan.est_reward)
