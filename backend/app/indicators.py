"""Indicator library (pure pandas/numpy, no TA-Lib needed).

All functions are causal: the value at bar *i* uses only bars <= i.
Input frames are indexed by bar START timestamp (tz-aware IST) with columns
open, high, low, close, volume.
"""
from __future__ import annotations

import numpy as np
import pandas as pd


def ema(s: pd.Series, n: int) -> pd.Series:
    return s.ewm(span=n, adjust=False).mean()


def rsi(close: pd.Series, n: int = 14) -> pd.Series:
    d = close.diff()
    up = d.clip(lower=0).ewm(alpha=1 / n, adjust=False).mean()
    dn = (-d.clip(upper=0)).ewm(alpha=1 / n, adjust=False).mean()
    rs = up / dn.replace(0, np.nan)
    return (100 - 100 / (1 + rs)).fillna(50)


def atr(df: pd.DataFrame, n: int = 14) -> pd.Series:
    pc = df["close"].shift()
    tr = pd.concat([df["high"] - df["low"], (df["high"] - pc).abs(), (df["low"] - pc).abs()], axis=1).max(axis=1)
    return tr.ewm(alpha=1 / n, adjust=False).mean()


def session_vwap(df: pd.DataFrame) -> pd.Series:
    """Session VWAP. For an index (no volume) this falls back to a session TWAP."""
    tp = (df["high"] + df["low"] + df["close"]) / 3
    day = df.index.date
    vol = df["volume"] if df["volume"].sum() > 0 else pd.Series(1.0, index=df.index)
    pv = (tp * vol).groupby(day).cumsum()
    v = vol.groupby(day).cumsum().replace(0, np.nan)
    return (pv / v).ffill()


def adx(df: pd.DataFrame, n: int = 14) -> pd.Series:
    up = df["high"].diff()
    dn = -df["low"].diff()
    plus_dm = np.where((up > dn) & (up > 0), up, 0.0)
    minus_dm = np.where((dn > up) & (dn > 0), dn, 0.0)
    a = atr(df, n).replace(0, np.nan)
    pdi = 100 * pd.Series(plus_dm, df.index).ewm(alpha=1 / n, adjust=False).mean() / a
    mdi = 100 * pd.Series(minus_dm, df.index).ewm(alpha=1 / n, adjust=False).mean() / a
    dx = 100 * (pdi - mdi).abs() / (pdi + mdi).replace(0, np.nan)
    return dx.ewm(alpha=1 / n, adjust=False).mean().fillna(0)


def supertrend(df: pd.DataFrame, n: int = 10, mult: float = 3.0) -> tuple[pd.Series, pd.Series]:
    a = atr(df, n).to_numpy()
    hl2 = ((df["high"] + df["low"]) / 2).to_numpy()
    close = df["close"].to_numpy()
    ub, lb = hl2 + mult * a, hl2 - mult * a
    fub, flb = ub.copy(), lb.copy()
    direction = np.ones(len(df), dtype=int)
    line = np.full(len(df), np.nan)
    for i in range(1, len(df)):
        fub[i] = ub[i] if (ub[i] < fub[i - 1] or close[i - 1] > fub[i - 1]) else fub[i - 1]
        flb[i] = lb[i] if (lb[i] > flb[i - 1] or close[i - 1] < flb[i - 1]) else flb[i - 1]
        if direction[i - 1] == 1:
            direction[i] = -1 if close[i] < flb[i] else 1
        else:
            direction[i] = 1 if close[i] > fub[i] else -1
        line[i] = flb[i] if direction[i] == 1 else fub[i]
    return pd.Series(line, df.index), pd.Series(direction, df.index)


def vw_momentum(df: pd.DataFrame, n: int = 10) -> pd.Series:
    """Volume-weighted average per-bar price change over n bars, in ATR units."""
    d = df["close"].diff()
    num = (d * df["volume"]).rolling(n).sum()
    den = df["volume"].rolling(n).sum().replace(0, np.nan)
    return (num / den) / atr(df).replace(0, np.nan)


def relative_volume(df: pd.DataFrame, n: int = 20) -> pd.Series:
    """Volume vs its recent average. An index has no volume: returns +inf so
    volume conditions never block (use NIFTY futures as the signal series to get real volume)."""
    if df["volume"].sum() == 0:
        return pd.Series(np.inf, index=df.index)
    return df["volume"] / df["volume"].rolling(n, min_periods=5).mean().shift(1)


def prev_day_levels(df: pd.DataFrame) -> tuple[pd.Series, pd.Series]:
    day = pd.Series(df.index.date, index=df.index)
    daily = df.groupby(day.values).agg(high=("high", "max"), low=("low", "min"))
    prev = daily.shift(1)
    return day.map(prev["high"]), day.map(prev["low"])


def opening_range(df: pd.DataFrame, minutes: int = 15) -> tuple[pd.Series, pd.Series]:
    """OR high/low, NaN until the range is complete (no look-ahead)."""
    idx = df.index
    mins = (idx.hour * 60 + idx.minute) - (9 * 60 + 15)
    in_or = (mins >= 0) & (mins < minutes)
    day = idx.date
    h = df["high"].where(in_or).groupby(day).transform("max")
    l = df["low"].where(in_or).groupby(day).transform("min")
    ready = mins >= minutes  # bar starting at 09:30 is the first after a complete 15m OR
    return h.where(ready), l.where(ready)


def vwap_crosses(close: pd.Series, vwap: pd.Series, n: int = 30) -> pd.Series:
    side = np.sign(close - vwap)
    flips = (side != side.shift()).astype(int)
    flips.iloc[0] = 0
    return flips.rolling(n, min_periods=1).sum()


def range_levels(df: pd.DataFrame, atr_s: pd.Series, lookback: int = 45, lag: int = 4,
                 touch_atr: float = 0.3) -> pd.DataFrame:
    """Two-level range established BEFORE the last ``lag`` bars (so a fresh poke
    outside the range does not move the levels it is judged against).

    rng_high / rng_low : extremes of bars [i-lag-lookback+1 .. i-lag]
    rng_top_touches    : bars in that window whose high came within touch_atr×ATR of rng_high
    rng_bot_touches    : same for lows near rng_low (touches are counted at most once per 3 bars)
    """
    from numpy.lib.stride_tricks import sliding_window_view as swv
    n = len(df)
    out = pd.DataFrame(index=df.index, columns=["rng_high", "rng_low", "rng_top_touches", "rng_bot_touches"],
                       dtype=float)
    if n < lookback + lag:
        return out
    h, l = df["high"].to_numpy(), df["low"].to_numpy()
    a = atr_s.to_numpy()
    wh, wl = swv(h, lookback), swv(l, lookback)           # window k covers bars k .. k+lookback-1
    mx, mn = wh.max(axis=1), wl.min(axis=1)
    end = np.arange(lookback - 1, n)                      # last bar of each window
    tol = touch_atr * a[end]
    near_top = wh >= (mx - tol)[:, None]
    near_bot = wl <= (mn + tol)[:, None]
    # de-duplicate consecutive touches: a touch counts if the bar 1 and 2 before it was not also a touch
    def count(m):
        m2 = m.copy()
        m2[:, 1:] &= ~m[:, :-1]
        m2[:, 2:] &= ~m[:, :-2]
        return m2.sum(axis=1)
    vals = np.full((n, 4), np.nan)
    idx = end + lag
    ok = idx < n
    vals[idx[ok], 0], vals[idx[ok], 1] = mx[ok], mn[ok]
    vals[idx[ok], 2], vals[idx[ok], 3] = count(near_top)[ok], count(near_bot)[ok]
    # a range must be built from TODAY's bars only (no overnight gap inside the window)
    dates = np.array(df.index.date)
    first = np.arange(n) - lag - lookback + 1
    same_day = np.zeros(n, bool)
    v = first >= 0
    same_day[v] = dates[first[v]] == dates[v]
    vals[~same_day] = np.nan
    out.iloc[:, :] = vals
    return out.astype(float)


def squeeze(df: pd.DataFrame, n: int = 20, base: int = 120, ratio: float = 0.65) -> tuple[pd.Series, pd.Series]:
    """Bollinger-band width relative to its own median: < ratio means volatility is compressed."""
    sma = df["close"].rolling(n).mean()
    bbw = 4 * df["close"].rolling(n).std() / sma
    rel = bbw / bbw.rolling(base, min_periods=40).median()
    sq = (rel < ratio).astype(float)
    # squeeze seen in any of the 5 bars BEFORE this one (the breakout bar itself expands the bands)
    return rel, sq.shift(1).rolling(5, min_periods=1).max()


def pivot_levels(df: pd.DataFrame, k: int = 3, lookback: int = 120) -> tuple[pd.Series, pd.Series]:
    """Nearest confirmed resistance above / support below the close.

    A pivot high at bar j is only *known* at bar j+k, so it is used from then on.
    """
    h, l, c = df["high"].to_numpy(), df["low"].to_numpy(), df["close"].to_numpy()
    n = len(df)
    ph = np.zeros(n, bool)
    pl = np.zeros(n, bool)
    for j in range(k, n - k):
        win_h = h[j - k:j + k + 1]
        win_l = l[j - k:j + k + 1]
        ph[j] = h[j] == win_h.max()
        pl[j] = l[j] == win_l.min()
    res = np.full(n, np.nan)
    sup = np.full(n, np.nan)
    for i in range(n):
        lo = max(0, i - lookback)
        hi = i - k  # last pivot index confirmed by bar i
        if hi <= lo:
            continue
        hs = h[lo:hi + 1][ph[lo:hi + 1]]
        ls = l[lo:hi + 1][pl[lo:hi + 1]]
        above = hs[hs > c[i]]
        below = ls[ls < c[i]]
        if above.size:
            res[i] = above.min()
        if below.size:
            sup[i] = below.max()
    return pd.Series(res, df.index), pd.Series(sup, df.index)


def resample(df1: pd.DataFrame, rule: str = "5min") -> pd.DataFrame:
    out = df1.resample(rule, origin="start_day", offset="15min", label="left", closed="left").agg(
        {"open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"})
    return out.dropna(subset=["open"])


def enrich(df: pd.DataFrame) -> pd.DataFrame:
    df = df.copy()
    df["ema9"] = ema(df["close"], 9)
    df["ema21"] = ema(df["close"], 21)
    df["rsi"] = rsi(df["close"], 14)
    df["atr"] = atr(df, 14)
    df["vwap"] = session_vwap(df)
    df["st_line"], df["st_dir"] = supertrend(df)
    df["vwm"] = vw_momentum(df)
    df["rvol"] = relative_volume(df)
    df["pdh"], df["pdl"] = prev_day_levels(df)
    return df


def build_features(df1: pd.DataFrame, settle_minutes: int = 2) -> pd.DataFrame:
    """1-minute features plus the last *closed* 5-minute bar's trend state."""
    f = enrich(df1)
    f["or_high"], f["or_low"] = opening_range(df1)
    f["os_high"], f["os_low"] = opening_range(df1, settle_minutes)   # opening "settle" range for strategy E
    f["atr_exp"] = f["atr"] / f["atr"].rolling(60, min_periods=20).median()
    f["vwap_x"] = vwap_crosses(f["close"], f["vwap"])
    day = pd.Series(df1.index.date, index=df1.index)
    closes = df1.groupby(day.values)["close"].last()
    f["prev_close"] = day.map(closes.shift(1))
    f["gap_pct"] = (f["day_open"] if "day_open" in f else df1["open"].groupby(df1.index.date).transform("first")) / f["prev_close"] - 1
    f["res"], f["sup"] = pivot_levels(df1)
    f["day_open"] = df1["open"].groupby(df1.index.date).transform("first")
    f["day_ret"] = f["close"] / f["day_open"] - 1
    f["hh10"] = df1["high"].rolling(10).max().shift(1)
    f["ll10"] = df1["low"].rolling(10).min().shift(1)
    rl = range_levels(df1, f["atr"])
    f = f.join(rl)
    f["bbw_rel"], f["sq_recent"] = squeeze(df1)
    # did price CLOSE beyond yesterday's high / low at any time in the last 30 bars (before this one)?
    f["broke_pdh"] = (df1["close"] > f["pdh"]).astype(float).shift(1).rolling(30, min_periods=1).max()
    f["broke_pdl"] = (df1["close"] < f["pdl"]).astype(float).shift(1).rolling(30, min_periods=1).max()

    f5 = enrich(resample(df1))
    f5["adx"] = adx(f5)
    f5 = f5[["close", "ema9", "ema21", "st_dir", "vwap", "adx"]].add_prefix("h_")
    # a 5m bar starting at t is closed (and usable) when the 1m bar starting at t+4 closes
    f5.index = f5.index + pd.Timedelta(minutes=4)
    f = pd.merge_asof(f.sort_index(), f5.sort_index(), left_index=True, right_index=True, direction="backward")
    f["h_trend"] = np.where((f["h_close"] > f["h_ema21"]) & (f["h_ema9"] > f["h_ema21"]) & (f["h_st_dir"] == 1), 1,
                    np.where((f["h_close"] < f["h_ema21"]) & (f["h_ema9"] < f["h_ema21"]) & (f["h_st_dir"] == -1), -1, 0))
    return f
