"""Supertrend view for the Sellers tab: NIFTY 1-minute candles (the engine's own, with the last few days'
history) resampled to 1/3/5/15-minute candles, Supertrend(ATR period, multiplier) on CLOSED candles only.
Information only – the momentum strategy does not use it."""
from __future__ import annotations

from datetime import datetime, timedelta

import pandas as pd

from .indicators import supertrend

TIMEFRAMES = (1, 3, 5, 15)


def candles(bars: list[dict], tf: int, now: datetime) -> pd.DataFrame:
    if not bars:
        return pd.DataFrame(columns=["open", "high", "low", "close"])
    df = pd.DataFrame(bars).set_index("ts").sort_index()[["open", "high", "low", "close"]]
    if tf > 1:      # NSE candles start at 09:15, which every one of 3/5/15 divides from midnight
        df = df.resample(f"{tf}min", label="left", closed="left").agg(
            {"open": "first", "high": "max", "low": "min", "close": "last"}).dropna()
    # closed candles only: drop the one still forming
    return df[df.index + timedelta(minutes=tf) <= now]


def view(bars: list[dict], now: datetime, tf: int = 5, n: int = 10, mult: float = 3.0, show: int = 60) -> dict:
    df = candles(bars, tf, now)
    if len(df) < n + 2:
        return {"tf": tf, "ready": False, "candles": [], "note": "not enough candles yet"}
    line, d = supertrend(df, n, mult)
    df = df.assign(st=line, dir=d)
    flips = df.index[df["dir"].ne(df["dir"].shift()) & df["dir"].shift().notna()]
    last = df.iloc[-1]
    tail = df.iloc[-show:] if show else df.iloc[0:0]
    return {
        "tf": tf, "ready": True, "n": n, "mult": mult,
        "dir": "UP" if last["dir"] == 1 else "DOWN",
        "level": round(float(last["st"]), 2),
        "close": round(float(last["close"]), 2),
        "distance": round(float(last["close"] - last["st"]), 2),
        "since": flips[-1].isoformat(timespec="minutes") if len(flips) else None,
        "candle_time": df.index[-1].isoformat(timespec="minutes"),
        "candles": [{"t": ts.isoformat(timespec="minutes"), "o": round(r.open, 2), "h": round(r.high, 2),
                     "l": round(r.low, 2), "c": round(r.close, 2), "st": round(float(r.st), 2), "d": int(r.dir)}
                    for ts, r in tail.iterrows()],
    }


def summary(bars: list[dict], now: datetime, n: int = 10, mult: float = 3.0) -> list[dict]:
    out = []
    for tf in TIMEFRAMES:
        v = view(bars, now, tf, n, mult, show=0)
        out.append({k: v.get(k) for k in ("tf", "ready", "dir", "level", "distance", "since")})
    return out
