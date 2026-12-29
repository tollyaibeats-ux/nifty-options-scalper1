"""Central configuration – NIFTY 50 weekly options, BUY SIDE ONLY.

Every value can be overridden with an environment variable of the same name
(upper-case), e.g. ``MAX_TRADES_PER_DAY=2``.  Risk limits have NO "unlimited"
defaults: live trading refuses to start unless they are set explicitly
(see ``Settings.live_readiness_problems``).
"""
from __future__ import annotations

import os
from datetime import time
from enum import Enum
from typing import Optional

from pydantic import BaseModel, Field


class TargetMode(str, Enum):
    RISK_MULTIPLE = "risk_multiple"  # DEFAULT: net profit target = TARGET_RR × the trade's net risk
    PER_SHARE = "per_share"          # target = ₹ NET profit per option unit (×lot size per lot)
    TOTAL_NET = "total_net"          # target = ₹ NET profit for the whole trade


class Settings(BaseModel):
    # ---------------- instrument ----------------
    underlying: str = "NIFTY"              # option/futures root name on NFO
    index_symbol: str = "NIFTY 50"         # spot index (NSE)
    vix_symbol: str = "INDIA VIX"
    display_indices: list[str] = Field(default_factory=lambda: ["NIFTY 50", "INDIA VIX"])
    strike_step: int = 50
    lot_size: int = 65                     # fallback only – live value is read from the instrument list
    tick_size: float = 0.05
    strike_choice: str = "ATM"             # ATM | ITM1 | OTM1
    chain_width: int = 10                  # strikes each side of ATM kept subscribed (quotes + OI levels)

    # ---------------- session times (IST) ----------------
    premarket_prep: time = time(9, 0)
    trading_start: time = time(9, 15)      # strategy E has its own settle period after 09:15
    last_entry: time = time(14, 45)
    square_off: time = time(15, 10)

    # ---------------- expiry day ----------------
    expiry_day_mode: str = "until"         # skip | until | allow
    expiry_day_last_entry: time = time(13, 0)

    # ---------------- profit target ----------------
    target_mode: TargetMode = TargetMode.RISK_MULTIPLE
    target_rr: float = 1.5                 # risk_multiple mode: win 1.5× what the trade risks (both net of charges)
    target_amount: float = 10.0            # per_share / total_net modes: ₹ NET after all charges + slippage

    # ---------------- hard risk limits ----------------
    max_trades_per_day: int = 3
    max_lots: int = 1
    max_position_value: Optional[float] = None   # ₹ premium outlay per position
    max_loss_per_trade: Optional[float] = None   # ₹ incl. charges
    max_daily_loss: Optional[float] = None
    daily_profit_limit: Optional[float] = None
    max_consecutive_losses: int = 2
    cooldown_minutes_after_loss: int = 15
    cooldown_minutes_after_win: int = 3
    max_order_attempts_per_day: int = 12
    min_seconds_between_orders: int = 5
    capital_utilisation: float = 1.0
    max_hold_minutes: int = 15             # time stop – bought options bleed while nothing happens
    max_premium_stop_pct: float = 35.0     # never risk more than this % of the premium

    # ---------------- option filters ----------------
    min_premium: float = 40.0
    max_premium: float = 400.0
    max_opt_spread_pct: float = 1.0        # bid-ask spread as % of premium
    delta_est: float = 0.5                 # premium move per index point, used to map index stops/targets
    min_reward_risk: float = 1.0
    max_stop_atr: float = 2.5              # on the underlying
    min_stop_atr: float = 1.0              # stop never closer than this many 1m ATRs (avoid noise stop-outs)
    max_target_atr: float = 3.0            # target must be reachable within this many underlying ATRs
    max_data_age_sec: float = 5.0

    # ---------------- market regime (no sideways) ----------------
    regime_filter: bool = True             # route strategies by market type (trend / range / no-trade)
    min_adx: float = 20.0                  # 5-minute ADX of the underlying
    min_atr_expansion: float = 0.9         # 1m ATR / its 60-bar median
    max_vwap_crosses: int = 4              # in the last 30 one-minute bars
    max_atr_pct: float = 0.35              # 1m ATR as % of index: above = chaotic, skip
    vix_spike_pct: float = 8.0             # pause if India VIX is up this % from its open
    events_file: str = "./data/events.json"

    # ---------------- range trading (H, I, J) ----------------
    range_min_touches: int = 2
    range_min_points: float = 40.0        # NIFTY points between the two levels
    range_target_fraction: float = 0.7    # target must fit within this share of the room to the other level
    range_strike_choice: str = "ITM1"     # higher delta, less time decay for small range moves
    range_on_expiry_day: bool = False

    # ---------------- opening gap strategy (E) ----------------
    gap_min_pct: float = 0.30
    open_settle_minutes: int = 2
    open_window_end: time = time(9, 45)

    # ---------------- costs ----------------
    brokerage_per_order: float = 20.0      # Zerodha may charge ₹40 if cash collateral < 50%
    slippage_ticks_per_side: int = 1
    assumed_spread: float = 0.10           # backtest only (₹ per unit, full spread)

    # ---------------- strategies ----------------
    enabled_strategies: list[str] = Field(default_factory=lambda: list("ABCDEFGHIJKL"))

    # ---------------- fast scalping ----------------
    fast_mode: bool = True                 # also check setups on the still-forming candle, every few seconds
    fast_eval_sec: float = 3.0             # how often to re-check the forming candle
    fast_min_bar_sec: int = 15             # ignore the first seconds of a new candle (too little information)

    # ---------------- trailing stop ----------------
    trail_enabled: bool = True
    breakeven_at_r: float = 1.0            # at +1R move the stop to breakeven (entry + charges)
    trail_start_r: float = 1.0             # from +1R ...
    trail_gap_r: float = 0.75              # ... keep the stop 0.75R below the best premium seen
    trail_start_points: float = 0.0        # >0: points mode – once +this in profit, trail ...
    trail_gap_points: float = 10.0         # ... this many premium points below the best price seen
    let_winners_run: bool = False          # true: no fixed target, the trailing stop decides the exit
    winner_cap_r: float = 4.0              # with let_winners_run, still take profit at +4R
    min_stop_update_sec: float = 2.0       # don't modify the broker stop more often than this

    # ---------------- Momentum burst trading (tick level)
    momentum_enabled: bool = False         # trade sudden NIFTY bursts automatically (with auto-trading started)
    momentum_only: bool = False            # True: the candle strategies (A–L) do not trade at all
    burst_points: float = 12.0             # NIFTY points ...
    burst_window_sec: float = 30.0         # ... within this many seconds
    burst_recent_sec: float = 10.0         # and at least BURST_RECENT_FRACTION of it in the last N seconds
    burst_recent_fraction: float = 0.5
    burst_min_ticks: int = 8               # need enough ticks in the window to trust the move
    break_enabled: bool = True             # rule 2: break of the previous high/low WITH momentum
    break_lookback_min: int = 15           # previous high/low = extreme of the last N closed minutes
    break_points: float = 6.0              # ... broken by at least this many NIFTY points ...
    break_window_sec: float = 20.0         # ... within this many seconds (accelerating, still at the extreme)
    break_recent_sec: float = 7.0          # "accelerating" = ≥ BURST_RECENT_FRACTION of the move in the last N s
    momentum_lots: int = 2
    momentum_target_points: float = 8.0    # option premium points above the fill
    momentum_stop_points: float = 6.0      # resting broker stop below the fill
    momentum_max_hold_sec: int = 40        # momentum trades are seconds long; never hold longer than this
    momentum_strike: str = "AUTO"          # AUTO = 1-ITM if its spread/premium/risk pass, else ATM | ATM | ITM1
    momentum_use_oi: bool = True           # OI walls as break / rejection levels
    reject_points: float = 6.0             # wall rejection: falls back this many NIFTY points with speed ...
    reject_near: float = 3.0               # ... after coming within this many points of the wall
    momentum_min_score: int = 70           # trigger 40 + futures 20 + option premium 20 + key level 20
    momentum_opt_confirm_points: float = 2.0   # chosen option must have gained this much ...
    momentum_opt_window_sec: float = 10.0      # ... over the last N seconds
    momentum_max_spread_pct: float = 1.5   # skip if the option's bid-ask spread is wider (% of premium)
    momentum_fade_points: float = 5.0      # exit early if NIFTY gives back this much from its best since entry
    momentum_on_expiry: bool = False       # no momentum entries on the weekly expiry day
    momentum_start: time = time(9, 17)     # skip the opening auction noise
    momentum_last_entry: time = time(14, 45)

    # ---------------- Quick Scalp (manual one-tap trades)
    max_manual_trades_per_day: int = 3     # manual trades have their own count (auto keeps MAX_TRADES_PER_DAY)
    scalp_lots: int = 2
    scalp_target_points: float = 8.0       # premium points above the fill
    scalp_stop_points: float = 6.0         # premium points below the fill (resting broker stop)
    scalp_strike: str = "ATM"              # ATM | ITM1 | OTM1

    # ---------------- noise-proof stops & profit locks (all OFF by default) ----------------
    stop_points: float = 0.0               # >0: fixed premium stop this many points below the entry
    target_points: float = 0.0             # >0: fixed premium target this many points above the entry
    stop_basis: str = "both"               # both | premium | nifty  (nifty = exit when NIFTY breaks the setup level)
    stop_on_close: bool = False            # judge the first stop on a CLOSED 1-minute candle, not on a touch
    backup_stop_points: float = 15.0       # with stop_on_close / nifty basis: hard broker stop this far below entry
    lock_steps: str = ""                   # e.g. "10:1,15:8": at +10 pts lock the stop at entry+1, at +15 at +8
    split_at_points: float = 0.0           # >0 and ≥2 lots: sell half at entry + this, rest stops at breakeven
    scratch_minutes: int = 0               # >0: exit if the trade has not reached +SCRATCH_POINTS by then
    scratch_points: float = 5.0
    pullback_atr: float = 0.0              # >0: after a signal, wait for NIFTY to dip this many ATRs before buying
    pullback_bars: int = 3                 # ... for at most this many minutes

    # ---------------- execution ----------------
    entry_fill_timeout_sec: float = 3.0
    exit_fill_timeout_sec: float = 2.0
    marketable_limit_buffer_ticks: int = 2
    stop_limit_buffer_ticks: int = 6
    algo_id: Optional[str] = None

    # ---------------- infra ----------------
    manual_hands_off: bool = False         # Quick Scalp / manual trades: no auto exits at all (you exit yourself)
    auto_resume_paper: bool = True         # paper: switch auto-trading back on after a restart
    record_ticks: bool = True              # save every live tick to data/ticks/YYYY-MM-DD.csv.gz
    tick_dir: str = "./data/ticks"
    database_url: str = "sqlite:///./data/scalper.db"
    data_source: str = "simulated"
    live_trading_allowed: bool = False

    def locks(self) -> list[tuple[float, float]]:
        """Parsed LOCK_STEPS as [(profit points, locked stop points above entry)], smallest first."""
        out = []
        for part in (self.lock_steps or "").replace(" ", "").split(","):
            if ":" in part:
                a, b = part.split(":", 1)
                try:
                    out.append((float(a), float(b)))
                except ValueError:
                    pass
        return sorted(out)

    def soft_first_stop(self) -> bool:
        """True when the first stop is judged on candle closes and a wider broker stop guards the gap."""
        return self.stop_on_close or self.stop_basis == "nifty"

    @classmethod
    def from_env(cls) -> "Settings":
        data: dict = {}
        for name, field in cls.model_fields.items():
            raw = os.getenv(name.upper())
            if raw is None or raw.strip() == "":
                continue
            raw = raw.strip()
            ann = str(field.annotation)
            if "list" in ann:
                data[name] = [s.strip() for s in raw.split(",") if s.strip()]
            elif "bool" in ann:
                data[name] = raw.lower() in ("1", "true", "yes")
            elif "time" in ann:
                h, m = raw.split(":")
                data[name] = time(int(h), int(m))
            else:
                data[name] = raw
        return cls(**data)

    def live_readiness_problems(self) -> list[str]:
        p = []
        if not self.live_trading_allowed:
            p.append("LIVE_TRADING_ALLOWED is not true on the server")
        for f in ("max_position_value", "max_loss_per_trade", "max_daily_loss", "daily_profit_limit"):
            if getattr(self, f) is None:
                p.append(f"{f.upper()} must be configured")
        if self.max_loss_per_trade and self.max_daily_loss and self.max_loss_per_trade > self.max_daily_loss:
            p.append("MAX_LOSS_PER_TRADE cannot exceed MAX_DAILY_LOSS")
        if self.max_trades_per_day > 3:
            p.append("MAX_TRADES_PER_DAY may not exceed 3")
        if self.data_source != "kite":
            p.append("DATA_SOURCE must be 'kite' (simulated data cannot drive live orders)")
        return p
