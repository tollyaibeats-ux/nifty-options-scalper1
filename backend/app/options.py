"""Option chain handling, strike selection, and Black-Scholes pricing.

Black-Scholes is used ONLY to (a) simulate option premiums in the backtester and
the demo feed, and (b) nothing else – live trading always uses real exchange
quotes for the actual contract.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import Iterable, Optional

from .models import Side


@dataclass(frozen=True)
class OptionContract:
    tradingsymbol: str
    token: int
    expiry: date
    strike: float
    opt_type: str        # CE | PE
    lot_size: int
    tick_size: float = 0.05


class OptionChain:
    """Built from Kite ``instruments("NFO")`` rows (or simulated rows of the same shape)."""

    def __init__(self, rows: Iterable[dict], underlying: str = "NIFTY"):
        self.options: list[OptionContract] = []
        self.futures: list[dict] = []
        for r in rows:
            if r.get("name") != underlying:
                continue
            exp = r["expiry"]
            if isinstance(exp, datetime):
                exp = exp.date()
            if r.get("instrument_type") in ("CE", "PE"):
                self.options.append(OptionContract(r["tradingsymbol"], int(r["instrument_token"]), exp,
                                                   float(r["strike"]), r["instrument_type"], int(r["lot_size"]),
                                                   float(r.get("tick_size") or 0.05)))
            elif r.get("instrument_type") == "FUT":
                self.futures.append({**r, "expiry": exp})
        self.by_symbol = {o.tradingsymbol: o for o in self.options}

    def expiries(self) -> list[date]:
        return sorted({o.expiry for o in self.options})

    def nearest_expiry(self, today: date) -> Optional[date]:
        """Nearest weekly expiry on or after today."""
        ex = [e for e in self.expiries() if e >= today]
        return ex[0] if ex else None

    def near_future(self, today: date) -> Optional[dict]:
        fs = sorted((f for f in self.futures if f["expiry"] >= today), key=lambda f: f["expiry"])
        return fs[0] if fs else None

    def contract(self, expiry: date, strike: float, opt_type: str) -> Optional[OptionContract]:
        for o in self.options:
            if o.expiry == expiry and o.strike == strike and o.opt_type == opt_type:
                return o
        return None

    def around(self, expiry: date, spot: float, step: int, width: int) -> list[OptionContract]:
        atm = round(spot / step) * step
        lo, hi = atm - width * step, atm + width * step
        return [o for o in self.options if o.expiry == expiry and lo <= o.strike <= hi]


def option_type_for(direction: Side) -> str:
    """Bullish -> buy a call; bearish -> buy a put.  We never sell options."""
    return "CE" if direction is Side.BUY else "PE"


def pick_strike(spot: float, direction: Side, step: int, choice: str = "ATM") -> float:
    atm = round(spot / step) * step
    shift = {"ATM": 0, "ITM1": -1, "OTM1": 1}.get(choice.upper(), 0)
    # for a CE, ITM means a LOWER strike; for a PE, ITM means a HIGHER strike
    return atm + shift * step * (1 if direction is Side.BUY else -1)


# ----------------------------------------------------------------------------- expiry schedule (backtest)

def weekly_expiry_for(d: date, weekday: int = 1, holidays: Optional[set[date]] = None) -> date:
    """Next weekly expiry on/after ``d``. NIFTY weekly expiry is Tuesday (weekday=1);
    if that day is a holiday the expiry moves to the previous trading day."""
    holidays = holidays or set()
    e = d + timedelta(days=(weekday - d.weekday()) % 7)
    adj = e
    while adj in holidays or adj.weekday() >= 5:
        adj -= timedelta(days=1)
    if adj < d:  # the adjusted expiry already passed -> following week
        return weekly_expiry_for(e + timedelta(days=1), weekday, holidays)
    return adj


def years_to_expiry(now: datetime, expiry: date) -> float:
    exp_dt = datetime.combine(expiry, time(15, 30), tzinfo=now.tzinfo)
    secs = max((exp_dt - now).total_seconds(), 60.0)
    return secs / (365.0 * 24 * 3600)


# ----------------------------------------------------------------------------- Black-Scholes

def _ncdf(x: float) -> float:
    return 0.5 * (1 + math.erf(x / math.sqrt(2)))


def bs_price(spot: float, strike: float, t: float, iv: float, opt_type: str, r: float = 0.065) -> float:
    if t <= 0 or iv <= 0:
        return max(0.0, spot - strike) if opt_type == "CE" else max(0.0, strike - spot)
    sq = iv * math.sqrt(t)
    d1 = (math.log(spot / strike) + (r + 0.5 * iv * iv) * t) / sq
    d2 = d1 - sq
    if opt_type == "CE":
        return spot * _ncdf(d1) - strike * math.exp(-r * t) * _ncdf(d2)
    return strike * math.exp(-r * t) * _ncdf(-d2) - spot * _ncdf(-d1)


def bs_delta(spot: float, strike: float, t: float, iv: float, opt_type: str, r: float = 0.065) -> float:
    if t <= 0 or iv <= 0:
        return (1.0 if spot > strike else 0.0) if opt_type == "CE" else (-1.0 if spot < strike else 0.0)
    d1 = (math.log(spot / strike) + (r + 0.5 * iv * iv) * t) / (iv * math.sqrt(t))
    return _ncdf(d1) if opt_type == "CE" else _ncdf(d1) - 1


def round_tick(x: float, tick: float = 0.05) -> float:
    return round(max(tick, round(x / tick) * tick), 2)
