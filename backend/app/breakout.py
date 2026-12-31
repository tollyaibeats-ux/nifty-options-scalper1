"""Breakout alerts (alerts only – nothing is traded automatically).

NIFTY futures, 1-minute candles, checked on every tick of the still-forming candle:

  CE: LTP > session VWAP, LTP > high of the last 5 closed candles AND > the 9:15–9:20 opening-range high,
      live candle volume ≥ 1.8 × average of the last 10 closed candles, live candle green and in the top 25%
      of its range.
  PE: the mirror image (below VWAP, below 5-candle low and opening-range low, red, bottom 25%).

Anti-chop: 5-candle range ≤ 35 pts, only 09:20–10:45 and 13:45–15:10, 180 s lock after any alert, max 5 a day.
Strike: NIFTY spot rounded to 50, one strike in the money (CE: ATM−50, PE: ATM+50).

Each alert is then followed for 2 minutes on the option price (or, if that strike has no ticks, futures × 0.6)
to record whether +14 or −8 came first – so the alerts can be judged after a few weeks."""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, time, timedelta
from pathlib import Path
from typing import Optional

WINDOWS = ((time(9, 20), time(10, 45)), (time(13, 45), time(15, 10)))
OR_START, OR_END = time(9, 15), time(9, 20)


@dataclass
class BreakoutCfg:
    box_bars: int = 5
    vol_bars: int = 10
    vol_mult: float = 1.8
    strength: float = 0.25          # top / bottom quarter of the live candle's range
    max_box: float = 35.0           # compression: 5-candle range must be ≤ this
    cooldown_sec: int = 180
    max_per_day: int = 5
    sl_pts: float = 8.0
    target_pts: float = 14.0
    hold_sec: int = 120
    delta: float = 0.6
    step: int = 50


@dataclass
class Alert:
    ts: datetime
    side: str                       # CE / PE
    strike: int
    spot: float
    fut: float
    vol_x: float
    vwap: float
    box_high: float
    box_low: float
    text: str
    symbol: Optional[str] = None
    entry_px: Optional[float] = None
    result: Optional[str] = None    # target / stop / time
    result_pts: Optional[float] = None
    result_at: Optional[str] = None
    est: bool = False               # outcome estimated from futures (no option ticks)
    best: float = 0.0
    worst: float = 0.0
    test: bool = False              # a test alert: not counted, not followed, not saved

    def to_dict(self) -> dict:
        d = {k: v for k, v in self.__dict__.items()}
        d["ts"] = self.ts.isoformat(timespec="seconds")
        return d


@dataclass
class BreakoutScanner:
    cfg: BreakoutCfg = field(default_factory=BreakoutCfg)
    day: Optional[str] = None
    alerts: list = field(default_factory=list)
    last_alert: Optional[datetime] = None
    checks: dict = field(default_factory=dict)

    def _new_day(self, now: datetime) -> None:
        d = now.date().isoformat()
        if self.day != d:
            self.day, self.alerts, self.last_alert = d, [], None

    @staticmethod
    def in_window(t: time) -> bool:
        return any(a <= t <= b for a, b in WINDOWS)

    def evaluate(self, now: datetime, closed: list, live: Optional[dict], ltp: float, spot: Optional[float]):
        """closed: today's closed 1-min futures candles (dicts with ts/open/high/low/close/volume), oldest first.
        live: the forming candle. Returns a new Alert or None; always refreshes self.checks for the screen."""
        self._new_day(now)
        c = self.cfg
        today = [b for b in closed if b["ts"].date() == now.date() and b["ts"].time() >= OR_START]
        orb = [b for b in today if b["ts"].time() < OR_END]
        real = [a for a in self.alerts if not a.test]
        ch: dict = {"time_ok": self.in_window(now.time()), "alerts_today": len(real),
                    "ltp": ltp, "spot": spot}
        self.checks = ch
        if live is None or len(today) < max(c.box_bars, 1) or len(orb) < 5:
            ch["note"] = "waiting for the 9:15–9:20 range and 5 closed candles"
            return None
        bars = today + [live]
        vol = sum(b["volume"] for b in bars)
        vwap = (sum((b["high"] + b["low"] + b["close"]) / 3 * b["volume"] for b in bars) / vol) if vol else None
        box = today[-c.box_bars:]
        box_hi, box_lo = max(b["high"] for b in box), min(b["low"] for b in box)
        or_hi, or_lo = max(b["high"] for b in orb), min(b["low"] for b in orb)
        base = today[-c.vol_bars:]
        avg_vol = sum(b["volume"] for b in base) / len(base) if base else 0
        vol_x = live["volume"] / avg_vol if avg_vol else 0.0
        rng = live["high"] - live["low"]
        pos = (ltp - live["low"]) / rng if rng > 0 else 0.5
        ch.update({"vwap": round(vwap, 2) if vwap else None, "box_high": box_hi, "box_low": box_lo,
                   "box_range": round(box_hi - box_lo, 2), "or_high": or_hi, "or_low": or_lo,
                   "vol_x": round(vol_x, 2), "candle_pos": round(pos, 2),
                   "compressed": box_hi - box_lo <= c.max_box})
        up = {"vwap": vwap is not None and ltp > vwap, "breakout": ltp > box_hi and ltp > or_hi,
              "volume": vol_x >= c.vol_mult, "candle": ltp > live["open"] and pos >= 1 - c.strength}
        dn = {"vwap": vwap is not None and ltp < vwap, "breakout": ltp < box_lo and ltp < or_lo,
              "volume": vol_x >= c.vol_mult, "candle": ltp < live["open"] and pos <= c.strength}
        ch["ce"], ch["pe"] = up, dn
        cool = self.last_alert is not None and (now - self.last_alert).total_seconds() < c.cooldown_sec
        ch["cooldown"] = cool
        if not ch["time_ok"] or cool or len(real) >= c.max_per_day or not ch["compressed"] or not spot:
            return None
        side = "CE" if all(up.values()) else "PE" if all(dn.values()) else None
        if side is None:
            return None
        atm = round(spot / c.step) * c.step
        strike = int(atm - c.step if side == "CE" else atm + c.step)
        text = (f"BUY NIFTY {strike} {side} | Spot: {spot:.2f} | Vol: {vol_x:.1f}x | SL: -{c.sl_pts:g} pts | "
                f"Target: +{c.target_pts:g} pts | Max Hold: {c.hold_sec // 60} mins")
        a = Alert(now, side, strike, round(spot, 2), ltp, round(vol_x, 2), round(vwap, 2), box_hi, box_lo, text)
        self.alerts.append(a)
        self.last_alert = now
        return a

    def follow(self, now: datetime, opt_px: dict, fut_ltp: Optional[float]) -> list:
        """Settle open alerts (+target / −stop / 2-minute time exit). opt_px: symbol → option LTP."""
        c, done = self.cfg, []
        for a in self.alerts:
            if a.result or a.test:
                continue
            px = opt_px.get(a.symbol) if a.symbol else None
            if a.entry_px is None and px:
                a.entry_px = px
            if a.entry_px is not None and px:
                move = px - a.entry_px
            elif fut_ltp is not None:
                a.est = True
                move = c.delta * (fut_ltp - a.fut) * (1 if a.side == "CE" else -1)
            else:
                continue
            a.best, a.worst = max(a.best, move), min(a.worst, move)
            age = (now - a.ts).total_seconds()
            if move >= c.target_pts:
                a.result, a.result_pts = "target", c.target_pts
            elif move <= -c.sl_pts:
                a.result, a.result_pts = "stop", -c.sl_pts
            elif age >= c.hold_sec:
                a.result, a.result_pts = "time", round(move, 2)
            if a.result:
                a.result_at = now.strftime("%H:%M:%S")
                done.append(a)
        return done


    def test_alert(self, now: datetime, side: str, spot: float, fut: float) -> Alert:
        """A clearly marked TEST alert in the real format (does not use the lock or the daily count)."""
        self._new_day(now)
        c = self.cfg
        atm = round(spot / c.step) * c.step
        strike = int(atm - c.step if side == "CE" else atm + c.step)
        text = (f"TEST · BUY NIFTY {strike} {side} | Spot: {spot:.2f} | Vol: 2.0x | SL: -{c.sl_pts:g} pts | "
                f"Target: +{c.target_pts:g} pts | Max Hold: {c.hold_sec // 60} mins")
        a = Alert(now, side, strike, round(spot, 2), fut, 2.0, fut, fut, fut, text, result="test", test=True)
        self.alerts.append(a)
        return a


class BreakoutLog:
    def __init__(self, path: Path):
        self.path = Path(path)

    def write(self, a: Alert) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a") as f:
            f.write(json.dumps(a.to_dict(), default=str) + "\n")

    def read(self, days: int = 30) -> list[dict]:
        if not self.path.exists():
            return []
        out = []
        for line in self.path.read_text().splitlines():
            try:
                out.append(json.loads(line))
            except ValueError:
                pass
        cut = (datetime.now() - timedelta(days=days)).date().isoformat()
        return [r for r in out if r.get("ts", "")[:10] >= cut]
