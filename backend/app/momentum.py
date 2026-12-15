"""Tick-level momentum detector – one strategy, several ways of spotting the same thing:
NIFTY suddenly "takes speed" and the move is likely to continue for a few more seconds.

Triggers (all need SPEED – a move that is accelerating, with the price still at the extreme):
  * fast move      – BURST_POINTS within BURST_WINDOW_SEC, ≥ BURST_RECENT_FRACTION of it in the last
                     BURST_RECENT_SEC seconds.
  * level break    – a fresh break of a key level (previous 15-min high/low = higher high / lower low,
                     or the highest-open-interest CALL strike above / PUT strike below) by
                     BREAK_POINTS within BREAK_WINDOW_SEC.
  * wall rejection – NIFTY runs into the call-OI wall (or put-OI wall), fails, and falls back
                     REJECT_POINTS with speed: trade the reversal away from the wall.

The engine then confirms a trigger (futures agree, option premium really moving, spread OK) and scores it.
Pure Python, no I/O: the same detector runs live and in tests / replays.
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
    kind: str = "speed"     # "speed" | "breakout" | "reject"
    level: Optional[float] = None
    level_name: str = ""    # e.g. "15-min high", "call OI wall"

    @property
    def speed(self) -> float:
        return abs(self.points) / max(self.seconds, 1.0)

    def describe(self) -> str:
        arrow = "up" if self.direction == "UP" else "down"
        base = f"NIFTY {self.points:+.1f} pts in {self.seconds:.0f}s"
        if self.kind == "breakout":
            what = {"15-min high": " (higher high)", "15-min low": " (lower low)"}.get(self.level_name, "")
            return f"broke {self.level_name} {self.level:.0f}{what} with speed – {base}"
        if self.kind == "reject":
            return f"rejected at {self.level_name} {self.level:.0f}, moving {arrow} with speed – {base}"
        return f"fast move {arrow} – {base}"

    def as_dict(self) -> dict:
        return {"time": self.ts.isoformat(), "direction": self.direction, "points": round(self.points, 2),
                "seconds": round(self.seconds, 1), "recent_points": round(self.recent_points, 2),
                "price": round(self.price, 2), "speed": round(self.speed, 2), "ticks": self.ticks,
                "kind": self.kind, "level": round(self.level, 2) if self.level is not None else None,
                "level_name": self.level_name}


class PriceWindow:
    """Last few seconds of (time, price) for one instrument – futures, an option, ..."""

    def __init__(self, keep_sec: float = 60.0):
        self.keep = keep_sec
        self.q: deque[tuple[datetime, float]] = deque()

    def add(self, ts: datetime, price: float) -> None:
        if self.q and ts < self.q[-1][0]:
            return
        self.q.append((ts, price))
        cutoff = ts - timedelta(seconds=self.keep)
        while self.q and self.q[0][0] < cutoff:
            self.q.popleft()

    def change(self, seconds: float, now: Optional[datetime] = None) -> Optional[float]:
        """Price change over the last ``seconds`` (None if there is not enough fresh data)."""
        if len(self.q) < 2:
            return None
        last_ts, last = self.q[-1]
        now = now or last_ts
        if (now - last_ts).total_seconds() > 5:
            return None
        start = last_ts - timedelta(seconds=seconds)
        if self.q[0][0] > start + timedelta(seconds=seconds * 0.5):
            return None                     # window not covered well enough yet
        first = next(p for t, p in self.q if t >= start)
        return last - first


@dataclass
class Levels:
    """Key levels for the break / rejection triggers (None = unknown)."""
    prev_high: Optional[float] = None       # highest high of the last N closed minutes
    prev_low: Optional[float] = None
    call_wall: Optional[float] = None       # strike with the most CALL open interest (resistance)
    put_wall: Optional[float] = None        # strike with the most PUT open interest (support)

    def up_levels(self) -> list[tuple[str, float]]:
        return [(n, v) for n, v in (("15-min high", self.prev_high), ("call OI wall", self.call_wall)) if v is not None]

    def down_levels(self) -> list[tuple[str, float]]:
        return [(n, v) for n, v in (("15-min low", self.prev_low), ("put OI wall", self.put_wall)) if v is not None]


class MomentumDetector:
    def __init__(self, points: float = 12.0, window_sec: float = 30.0, recent_sec: float = 10.0,
                 recent_fraction: float = 0.5, min_ticks: int = 8, rearm_sec: float = 60.0,
                 break_points: float = 6.0, break_window_sec: float = 20.0, break_recent_sec: float = 7.0,
                 reject_points: float = 6.0, reject_near: float = 3.0):
        self.points, self.window_sec, self.recent_sec = points, window_sec, recent_sec
        self.recent_fraction, self.min_ticks, self.rearm_sec = recent_fraction, min_ticks, rearm_sec
        self.break_points, self.break_window_sec, self.break_recent_sec = break_points, break_window_sec, break_recent_sec
        self.reject_points, self.reject_near = reject_points, reject_near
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
        cutoff = ts - timedelta(seconds=max(self.window_sec, self.break_window_sec) + 5)
        while self.ticks and self.ticks[0][0] < cutoff:
            self.ticks.popleft()

    # ------------------------------------------------------------------ helpers
    def _rearmed(self, direction: str, ts: datetime) -> bool:
        lb = self.last_burst
        return not (lb and lb.direction == direction and (ts - lb.ts).total_seconds() < self.rearm_sec)

    def _win(self, last_ts: datetime, seconds: float) -> list[tuple[datetime, float]]:
        start = last_ts - timedelta(seconds=seconds)
        return [(t, p) for t, p in self.ticks if t >= start]

    def _accelerating(self, win, last_ts, last, move, recent_sec: float) -> tuple[bool, float]:
        # a steady drift puts recent_sec/window of the move in the recent part; RECENT_FRACTION must be
        # above that ratio, so only a move that is speeding up passes
        rstart = last_ts - timedelta(seconds=recent_sec)
        r_first = next(p for t, p in win if t >= rstart)
        recent = last - r_first
        return (recent * (1 if move > 0 else -1)) >= self.recent_fraction * abs(move), recent

    # ------------------------------------------------------------------ main entry
    def check(self, now: Optional[datetime] = None, levels: Optional[Levels] = None) -> Optional[Burst]:
        """Return a NEW trigger if one is happening now (at most one per direction per REARM_SEC)."""
        if not self.ticks:
            return None
        last_ts, last = self.ticks[-1]
        now = now or last_ts
        if (now - last_ts).total_seconds() > 3:      # stale feed: no decisions on old prices
            return None
        lv = levels or Levels()
        b = self._breakout(last_ts, last, lv) or self._reject(last_ts, last, lv) or self._speed(last_ts, last)
        if b is None or not self._rearmed(b.direction, last_ts):
            return None
        self.last_burst = b
        self.bursts_today += 1
        return b

    def _speed(self, last_ts, last) -> Optional[Burst]:
        win = self._win(last_ts, self.window_sec)
        if len(win) < self.min_ticks:
            return None
        first_ts, first = win[0]
        move = last - first
        if abs(move) < self.points:
            return None
        acc, recent = self._accelerating(win, last_ts, last, move, self.recent_sec)
        if not acc:
            return None
        prices = [p for _, p in win]
        if (move > 0 and last < max(prices)) or (move < 0 and last > min(prices)):
            return None                               # already pulling back
        return Burst(last_ts, "UP" if move > 0 else "DOWN", move, (last_ts - first_ts).total_seconds(), recent,
                     last, len(win))

    def _breakout(self, last_ts, last, lv: Levels) -> Optional[Burst]:
        win = self._win(last_ts, self.break_window_sec)
        if len(win) < max(3, self.min_ticks // 2):
            return None
        first_ts, first = win[0]
        move = last - first
        prices = [p for _, p in win]
        hit = None
        if move >= self.break_points and last >= max(prices):
            broken = [(n, v) for n, v in lv.up_levels() if first <= v < last]   # fresh break inside the window
            if broken:
                hit = ("UP",) + max(broken, key=lambda x: x[1])
        elif -move >= self.break_points and last <= min(prices):
            broken = [(n, v) for n, v in lv.down_levels() if first >= v > last]
            if broken:
                hit = ("DOWN",) + min(broken, key=lambda x: x[1])
        if not hit:
            return None
        acc, recent = self._accelerating(win, last_ts, last, move, self.break_recent_sec)
        if not acc:
            return None
        return Burst(last_ts, hit[0], move, (last_ts - first_ts).total_seconds(), recent, last, len(win),
                     kind="breakout", level=hit[2], level_name=hit[1])

    def _reject(self, last_ts, last, lv: Levels) -> Optional[Burst]:
        """Ran into an OI wall and is falling back with speed (still on the near side of the wall)."""
        win = self._win(last_ts, self.break_window_sec)
        if len(win) < max(3, self.min_ticks // 2):
            return None
        prices = [p for _, p in win]
        hi, lo = max(prices), min(prices)
        if lv.call_wall is not None and hi >= lv.call_wall - self.reject_near and last < lv.call_wall \
                and hi - last >= self.reject_points and last == min(prices[prices.index(hi):]):
            direction, level, name, peak_i = "DOWN", lv.call_wall, "call OI wall", prices.index(hi)
        elif lv.put_wall is not None and lo <= lv.put_wall + self.reject_near and last > lv.put_wall \
                and last - lo >= self.reject_points and last == max(prices[prices.index(lo):]):
            direction, level, name, peak_i = "UP", lv.put_wall, "put OI wall", prices.index(lo)
        else:
            return None
        seg = win[peak_i:]                            # the move back after touching the wall
        if len(seg) < 3:
            return None
        move = last - seg[0][1]
        acc, recent = self._accelerating(seg, last_ts, last, move, self.break_recent_sec)
        if not acc:
            return None
        return Burst(last_ts, direction, move, (last_ts - seg[0][0]).total_seconds(), recent, last, len(seg),
                     kind="reject", level=level, level_name=name)
