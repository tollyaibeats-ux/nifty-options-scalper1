"""Tick-level momentum burst detector.

Rule 1 – speed burst: NIFTY "takes speed" in one direction:
  * it moved at least BURST_POINTS within the last BURST_WINDOW_SEC seconds,
  * at least BURST_RECENT_FRACTION of that move happened in the last BURST_RECENT_SEC seconds
    (the move is accelerating, not fading), and
  * the latest price is the high (up burst) / low (down burst) of the window, so it is still going.

Rule 2 – breakout burst (higher high / lower low with momentum): NIFTY breaks the previous high
(the highest high of the last BREAK_LOOKBACK_MIN closed minutes) upward – or the previous low
downward – and the break comes with speed: at least BREAK_POINTS within BREAK_WINDOW_SEC, accelerating,
with the price still at the extreme. The break itself must happen inside that window (a fresh break,
not a market that has been above the level for a while).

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
    kind: str = "speed"     # "speed" | "breakout"
    level: Optional[float] = None   # the previous high/low that was broken (breakout bursts)

    @property
    def speed(self) -> float:
        return abs(self.points) / max(self.seconds, 1.0)

    def as_dict(self) -> dict:
        return {"time": self.ts.isoformat(), "direction": self.direction, "points": round(self.points, 2),
                "seconds": round(self.seconds, 1), "recent_points": round(self.recent_points, 2),
                "price": round(self.price, 2), "speed": round(self.speed, 2), "ticks": self.ticks,
                "kind": self.kind, "level": round(self.level, 2) if self.level is not None else None}


class MomentumDetector:
    def __init__(self, points: float = 12.0, window_sec: float = 30.0, recent_sec: float = 10.0,
                 recent_fraction: float = 0.5, min_ticks: int = 8, rearm_sec: float = 60.0,
                 break_points: float = 6.0, break_window_sec: float = 20.0, break_recent_sec: float = 7.0):
        self.points, self.window_sec, self.recent_sec = points, window_sec, recent_sec
        self.recent_fraction, self.min_ticks, self.rearm_sec = recent_fraction, min_ticks, rearm_sec
        self.break_points, self.break_window_sec, self.break_recent_sec = break_points, break_window_sec, break_recent_sec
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

    def _rearmed(self, direction: str, ts: datetime) -> bool:
        lb = self.last_burst
        return not (lb and lb.direction == direction and (ts - lb.ts).total_seconds() < self.rearm_sec)

    def _emit(self, b: Burst) -> Burst:
        self.last_burst = b
        self.bursts_today += 1
        return b

    def check(self, now: Optional[datetime] = None, prev_high: Optional[float] = None,
              prev_low: Optional[float] = None) -> Optional[Burst]:
        """Return a NEW burst if one is happening now (at most one per direction per REARM_SEC).
        ``prev_high`` / ``prev_low``: the previous swing high/low for the breakout rule (None = off)."""
        if not self.ticks:
            return None
        last_ts, last = self.ticks[-1]
        now = now or last_ts
        if (now - last_ts).total_seconds() > 3:      # stale feed: no decisions on old prices
            return None
        b = self._speed(last_ts, last)
        if b is None and (prev_high is not None or prev_low is not None):
            b = self._breakout(last_ts, last, prev_high, prev_low)
        return self._emit(b) if b else None

    def _accelerating(self, win, last_ts, last, move, recent_sec: Optional[float] = None) -> tuple[bool, float]:
        # a steady drift puts recent_sec/window of the move in the recent part; RECENT_FRACTION must be
        # above that ratio, so only a move that is speeding up passes
        rstart = last_ts - timedelta(seconds=recent_sec or self.recent_sec)
        r_first = next(p for t, p in win if t >= rstart)
        recent = last - r_first
        return (recent * (1 if move > 0 else -1)) >= self.recent_fraction * abs(move), recent

    def _breakout(self, last_ts, last, prev_high, prev_low) -> Optional[Burst]:
        start = last_ts - timedelta(seconds=self.break_window_sec)
        win = [(t, p) for t, p in self.ticks if t >= start]
        if len(win) < max(3, self.min_ticks // 2):
            return None
        first_ts, first = win[0]
        move = last - first
        prices = [p for _, p in win]
        if prev_high is not None and move >= self.break_points and last > prev_high and first <= prev_high \
                and last >= max(prices):
            direction, level = "UP", prev_high
        elif prev_low is not None and -move >= self.break_points and last < prev_low and first >= prev_low \
                and last <= min(prices):
            direction, level = "DOWN", prev_low
        else:
            return None
        acc, recent = self._accelerating(win, last_ts, last, move, self.break_recent_sec)
        if not acc or not self._rearmed(direction, last_ts):
            return None
        return Burst(last_ts, direction, move, (last_ts - first_ts).total_seconds(), recent, last, len(win),
                     kind="breakout", level=level)

    def _speed(self, last_ts, last) -> Optional[Burst]:
        start = last_ts - timedelta(seconds=self.window_sec)
        win = [(t, p) for t, p in self.ticks if t >= start]
        if len(win) < self.min_ticks:
            return None
        first_ts, first = win[0]
        move = last - first
        if abs(move) < self.points:
            return None
        acc, recent = self._accelerating(win, last_ts, last, move)
        if not acc:
            return None                               # not accelerating
        up = move > 0
        prices = [p for _, p in win]
        if (up and last < max(prices)) or (not up and last > min(prices)):
            return None                               # already pulling back
        direction = "UP" if up else "DOWN"
        if not self._rearmed(direction, last_ts):
            return None
        return Burst(last_ts, direction, move, (last_ts - first_ts).total_seconds(), recent, last, len(win))
