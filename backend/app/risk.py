"""Daily risk governor.  Pure state machine – no I/O – so it is identical in
backtest, paper and live mode.

Rules enforced (all mandatory):
* max completed trades per day (3); failed/unfilled orders are NOT trades
* one open position at a time
* daily loss limit and daily profit limit => stop for the day
* max consecutive losses => stop for the day
* cooldown after every exit (longer after a loss) – no revenge re-entry
* no same-symbol same-direction re-entry after a stop-loss on that day
* order-attempt cap and minimum spacing between order attempts
* no entries outside the entry window; forced square-off time
* manual halt (emergency stop) and system halt (data/broker failure)
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Optional

from .config import Settings


@dataclass
class RiskState:
    day: Optional[date] = None
    completed_trades: int = 0        # automated trades
    manual_trades: int = 0           # one-tap / manual trades (own daily limit)
    realized_net: float = 0.0
    consecutive_losses: int = 0
    cooldown_until: Optional[datetime] = None
    order_attempts: int = 0
    last_order_attempt: Optional[datetime] = None
    stopped_out: set = field(default_factory=set)   # {(symbol, side)}
    halted_reason: str = ""          # stops new entries for the rest of the day
    manual_pause: bool = False
    position_open: bool = False
    peak_equity: float = 0.0
    max_drawdown: float = 0.0


MANUAL_STRATEGIES = ("MANUAL", "SCALP")      # user-placed trades: own daily count, no streak/cooldown rules


class RiskManager:
    def __init__(self, settings: Settings):
        self.s = settings
        self.st = RiskState()

    # ------------------------------------------------------------------
    def new_day(self, d: date) -> None:
        if self.st.day != d:
            self.st = RiskState(day=d)

    def can_enter(self, now: datetime, symbol: str = "", side: str = "", manual: bool = False) -> tuple[bool, str]:
        """``manual`` = a one-tap trade by the user: own daily count, no cooldown / re-entry block and not
        affected by 'pause' (which only stops the automation). Halts, loss/profit limits, the entry window,
        order-rate limits and one-position-at-a-time still apply."""
        self.new_day(now.date())   # must run before reading self.st
        s, st = self.s, self.st
        t = now.time()
        if st.halted_reason:
            return False, f"halted: {st.halted_reason}"
        if st.position_open:
            return False, "position already open"
        if manual:
            if st.manual_trades >= s.max_manual_trades_per_day:
                return False, f"manual trade limit ({s.max_manual_trades_per_day}/day) reached"
            if t < s.trading_start or t > s.last_entry:
                return False, "outside entry window"
            if st.order_attempts >= s.max_order_attempts_per_day:
                return False, "order attempt limit reached"
            if st.last_order_attempt and (now - st.last_order_attempt).total_seconds() < s.min_seconds_between_orders:
                return False, "order rate limit"
            return True, ""
        if st.manual_pause:
            return False, "paused"
        if st.completed_trades >= s.max_trades_per_day:
            return False, "daily trade limit reached"
        if t < s.trading_start or t > s.last_entry:
            return False, "outside entry window"
        if st.cooldown_until and now < st.cooldown_until:
            return False, f"cooldown until {st.cooldown_until:%H:%M}"
        if st.order_attempts >= s.max_order_attempts_per_day:
            return False, "order attempt limit reached"
        if st.last_order_attempt and (now - st.last_order_attempt).total_seconds() < s.min_seconds_between_orders:
            return False, "order rate limit"
        if symbol and (symbol, side) in st.stopped_out:
            return False, "no re-entry after stop-loss in same symbol/direction"
        return True, ""

    def must_square_off(self, now: datetime) -> bool:
        return now.time() >= self.s.square_off

    # ------------------------------------------------------------------
    def record_order_attempt(self, now: datetime) -> None:
        self.st.order_attempts += 1
        self.st.last_order_attempt = now

    def on_entry_filled(self) -> None:
        self.st.position_open = True

    def on_entry_failed(self) -> None:
        self.st.position_open = False  # an unfilled order is not a completed trade

    def on_trade_closed(self, now: datetime, net: float, symbol: str, side: str, reason: str,
                        manual: bool = False) -> None:
        if self.st.day is None:
            self.st.day = now.date()
        s, st = self.s, self.st
        st.position_open = False
        st.realized_net += net
        st.peak_equity = max(st.peak_equity, st.realized_net)
        st.max_drawdown = max(st.max_drawdown, st.peak_equity - st.realized_net)
        if manual:
            st.manual_trades += 1
            # money limits apply to everything; streak / cooldown rules are for the automation only
            if s.max_daily_loss is not None and st.realized_net <= -abs(s.max_daily_loss):
                st.halted_reason = "daily loss limit reached"
            elif s.daily_profit_limit is not None and st.realized_net >= s.daily_profit_limit:
                st.halted_reason = "daily profit limit reached"
            return
        st.completed_trades += 1
        if net < 0:
            st.consecutive_losses += 1
            st.cooldown_until = now + timedelta(minutes=s.cooldown_minutes_after_loss)
        else:
            st.consecutive_losses = 0
            st.cooldown_until = now + timedelta(minutes=s.cooldown_minutes_after_win)
        if reason == "stop":
            st.stopped_out.add((symbol, side))
        if s.max_daily_loss is not None and st.realized_net <= -abs(s.max_daily_loss):
            st.halted_reason = "daily loss limit reached"
        elif s.daily_profit_limit is not None and st.realized_net >= s.daily_profit_limit:
            st.halted_reason = "daily profit limit reached"
        elif st.consecutive_losses >= s.max_consecutive_losses:
            st.halted_reason = f"{st.consecutive_losses} consecutive losses"
        # the auto trade limit is checked in can_enter; it must not halt manual trades

    def restore(self, d: date, trades: list, halted_reason: str = "", tz=None) -> None:
        """Rebuild today's counters after a restart from today's closed trades (oldest first), so a
        restart can never hand out a fresh trade/loss budget. ``halted_reason``: a persisted kill switch."""
        self.st = RiskState(day=d)
        for t in sorted(trades, key=lambda x: x.exit_time.replace(tzinfo=None)):
            manual = t.strategy in MANUAL_STRATEGIES
            side = "BUY" if t.side == "CE" else "SELL"
            ts = t.exit_time if (t.exit_time.tzinfo or tz is None) else t.exit_time.replace(tzinfo=tz)  # DB drops tz
            self.on_trade_closed(ts, t.net_pnl, "NIFTY", side, t.exit_reason, manual=manual)
        if halted_reason:
            self.st.halted_reason = halted_reason

    def halt(self, reason: str) -> None:
        if not self.st.halted_reason:
            self.st.halted_reason = reason

    def snapshot(self, now: Optional[datetime] = None) -> dict:
        st = self.st
        cd = st.cooldown_until if (st.cooldown_until and (now is None or st.cooldown_until > now)) else None
        return {
            "day": st.day.isoformat() if st.day else None,
            "completed_trades": st.completed_trades,
            "remaining_trades": max(0, self.s.max_trades_per_day - st.completed_trades),
            "manual_trades": st.manual_trades,
            "remaining_manual": max(0, self.s.max_manual_trades_per_day - st.manual_trades),
            "realized_net": round(st.realized_net, 2),
            "consecutive_losses": st.consecutive_losses,
            "cooldown_until": cd.isoformat() if cd else None,
            "order_attempts": st.order_attempts,
            "halted_reason": st.halted_reason,
            "paused": st.manual_pause,
            "max_drawdown": round(st.max_drawdown, 2),
        }
