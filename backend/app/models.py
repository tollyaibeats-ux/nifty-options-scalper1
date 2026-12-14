from __future__ import annotations

from dataclasses import dataclass, field, asdict
from datetime import date, datetime
from enum import Enum
from typing import Optional


class Side(str, Enum):
    BUY = "BUY"    # long
    SELL = "SELL"  # short

    @property
    def exit_side(self) -> "Side":
        return Side.SELL if self is Side.BUY else Side.BUY

    @property
    def sign(self) -> int:
        return 1 if self is Side.BUY else -1


@dataclass
class Signal:
    symbol: str
    strategy: str
    side: Side
    ref_price: float      # close of the signal bar
    stop: float
    atr: float
    score: float          # used only to rank simultaneous signals
    reason: str
    bar_time: datetime
    room: Optional[float] = None   # index points available to the opposite level (range trades)


@dataclass
class TradePlan:
    """Plan to BUY one option contract (CE for bullish, PE for bearish)."""
    signal: Signal
    qty: int              # units (= lots × lot_size)
    entry_est: float      # premium
    stop: float           # premium stop
    target: float         # premium target
    est_charges: float
    est_risk: float       # ₹ loss if stopped, incl. charges + slippage
    est_reward: float     # ₹ net at target
    symbol: str = ""      # option tradingsymbol
    lots: int = 1
    lot_size: int = 1
    underlying_stop: float = 0.0   # invalidation level on the underlying
    opt_type: str = ""
    strike: float = 0.0
    expiry: Optional[date] = None
    hard_stop: float = 0.0         # broker stop when the first stop is judged on candle closes (0 = same as stop)

    @property
    def reward_risk(self) -> float:
        return self.est_reward / self.est_risk if self.est_risk > 0 else 0.0


@dataclass
class TradeRecord:
    symbol: str          # option tradingsymbol
    strategy: str
    side: str            # CE (bullish) or PE (bearish) – always bought
    qty: int
    entry_time: datetime
    entry_price: float
    exit_time: datetime
    exit_price: float
    exit_reason: str
    gross_pnl: float
    charges: float
    net_pnl: float
    stop: float
    target: float
    mode: str = "paper"
    id: Optional[int] = None

    def as_dict(self) -> dict:
        d = asdict(self)
        d["entry_time"] = self.entry_time.isoformat()
        d["exit_time"] = self.exit_time.isoformat()
        return d


@dataclass
class OrderUpdate:
    order_id: str
    status: str            # OPEN, COMPLETE, CANCELLED, REJECTED, TRIGGER PENDING, ...
    filled_qty: int
    pending_qty: int
    avg_price: float
    status_message: str = ""
    tag: str = ""

    @property
    def is_final(self) -> bool:
        return self.status in ("COMPLETE", "CANCELLED", "REJECTED")


@dataclass
class Tick:
    symbol: str
    ltp: float
    volume_traded: int     # cumulative day volume
    ts: datetime
    bid: Optional[float] = None
    ask: Optional[float] = None
    oi: Optional[int] = None
    prev_close: Optional[float] = None   # exchange's official previous close (Kite ohlc.close)


@dataclass
class PositionState:
    symbol: str
    strategy: str
    side: Side
    qty: int
    entry_price: float
    entry_time: datetime
    stop: float
    target: float
    stop_order_id: Optional[str] = None
    est_charges: float = 0.0
    unrealized: float = 0.0
    ltp: float = 0.0
    extra: dict = field(default_factory=dict)
