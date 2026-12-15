"""Tick-level momentum burst detector.

A burst = NIFTY "takes speed" in one direction:
  * it moved at least BURST_POINTS within the last BURST_WINDOW_SEC seconds,
  * at least BURST_RECENT_FRACTION of that move happened in the last BURST_RECENT_SEC seconds
    (the move is accelerating, not fading), and
  * the latest price is the high (up burst) / low (down burst) of the window, so it is still going.

Pure Python, no I/O: the same detector runs live (fed from the tick stream) and in tests / replays.
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Optional


@dataclass
class Burst:
    ts: datetime
    direction: str          # "UP" | "DOWN"
    points: float           # NIFTY points moved inside the window (signed)
    seconds: float          # how long the move took (first tick of the window -> now)
    recent_points: float    # part of the move inside the recent sub-window (signed)
    price: float            # NIFTY price when detected
    ticks: int

    @property
    def speed(self) -> float:
        return abs(self.points) / max(self.seconds, 1.0)

    def as_dict(self) -> dict:
        return {"time": self.ts.isoformat(), "direction": self.direction, "points": round(self.points, 2),
                "seconds": round(self.seconds, 1), "recent_points": round(self.recent_points, 2),
                "price": round(self.price, 2), "speed": round(self.speed, 2), "ticks": self.ticks}


class MomentumDetector:
    def __init__(self, points: float = 12.0, window_sec: float = 30.0, recent_sec: float = 10.0,
                 recent_fraction: float = 0.5, min_ticks: int = 8, rearm_sec: float = 60.0):
        self.points, self.window_sec, self.recent_sec = points, window_sec, recent_sec
        self.recent_fraction, self.min_ticks, self.rearm_sec = recent_fraction, min_ticks, rearm_sec
        self.ticks: deque[tuple[datetime, float]] = deque()
        self.last_burst: Optional[Burst] = None
        self.bursts_today = 0
        self._day = None

    def add(self, ts: datetime, price: float) -> None:
        if self._day != ts.date():
            self._day = ts.date()
            self.ticks.clear()
            self.bursts_today = 0
            self.last_burst = None
        if self.ticks and ts < self.ticks[-1][0]:
            return                                   # out-of-order tick: ignore
        self.ticks.append((ts, price))
        cutoff = ts - timedelta(seconds=self.window_sec + 5)
        while self.ticks and self.ticks[0][0] < cutoff:
            self.ticks.popleft()

    def check(self, now: Optional[datetime] = None) -> Optional[Burst]:
        """Return a NEW burst if one is happening now (at most one per direction per REARM_SEC)."""
        if not self.ticks:
            return None
        last_ts, last = self.ticks[-1]
        now = now or last_ts
        if (now - last_ts).total_seconds() > 3:      # stale feed: no decisions on old prices
            return None
        start = last_ts - timedelta(seconds=self.window_sec)
        win = [(t, p) for t, p in self.ticks if t >= start]
        if len(win) < self.min_ticks:
            return None
        first_ts, first = win[0]
        move = last - first
        if abs(move) < self.points:
            return None
        rstart = last_ts - timedelta(seconds=self.recent_sec)
        r_first = next(p for t, p in win if t >= rstart)
        recent = last - r_first
        up = move > 0
        if (recent * (1 if up else -1)) < self.recent_fraction * abs(move):
            return None                               # not accelerating
        prices = [p for _, p in win]
        if (up and last < max(prices)) or (not up and last > min(prices)):
            return None                               # already pulling back
        direction = "UP" if up else "DOWN"
        lb = self.last_burst
        if lb and lb.direction == direction and (last_ts - lb.ts).total_seconds() < self.rearm_sec:
            return None
        b = Burst(last_ts, direction, move, (last_ts - first_ts).total_seconds(), recent, last, len(win))
        self.last_burst = b
        self.bursts_today += 1
        return b
