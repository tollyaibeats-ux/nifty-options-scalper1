"""NIFTY options-buying scalping research study (information only – trades nothing).

  fetch_data(kite, dir)   → NIFTY futures (continuous, with volume), NIFTY 50 spot and India VIX 1-minute candles,
                            saved to dir/*.csv.gz (runs in the app; needs the Kite login)
  python -m app.research <dir>   → the whole study on the saved files, in its own process (no Kite login needed),
                            writes dir/results.json and prints compact result lines ("research …") to the log

Method (no look-ahead): every rule is evaluated on a CLOSED 1-minute candle and the trade enters at the NEXT
candle's open. Option P&L is modelled as delta × the futures move (Kite keeps no history of expired options),
with Zerodha charges and slippage. Exits are checked on 1-minute highs/lows; if stop and target fall inside the
same candle the stop is assumed first. Days are split in time order: first 60 % in-sample, last 40 % out-of-sample;
walk-forward and Monte Carlo on top. These are minute-level results: nothing here verifies 5–40 second execution."""
from __future__ import annotations

import json
import math
import sys
import time as _time
from dataclasses import dataclass, field, replace
from datetime import date, datetime, time, timedelta
from pathlib import Path

import numpy as np
import pandas as pd

from .charges import net_pnl

TUE_EXPIRY_FROM = date(2025, 9, 1)          # NIFTY weekly expiry moved from Thursday to Tuesday (Sep 2025)


# =============================================================== data
def _token(kite, name, inst_type):
    inst = [i for i in kite.instruments("NFO") if i["name"] == name and i["instrument_type"] == inst_type
            and i["expiry"] >= date.today()]
    return min(inst, key=lambda i: i["expiry"])["instrument_token"]


def _pull(kite, tok, days, continuous=False, sleep=0.4):
    end = datetime.now()
    if end.time() < time(15, 35):
        end = end.replace(hour=0, minute=0, second=0, microsecond=0)
    start, rows, to = end - timedelta(days=days), [], end
    while to > start:
        frm = max(start, to - timedelta(days=59))
        try:
            rows += kite.historical_data(tok, frm, to, "minute", continuous=continuous)
        except Exception:
            if not continuous:
                raise
            rows += kite.historical_data(tok, frm, to, "minute")
        to = frm - timedelta(minutes=1)
        _time.sleep(sleep)
    df = pd.DataFrame(rows)
    if df.empty:
        return df
    df = df.drop_duplicates("date").sort_values("date")
    df["date"] = pd.to_datetime(df["date"]).dt.tz_localize(None) if df["date"].dt.tz is None else \
        pd.to_datetime(df["date"]).dt.tz_convert("Asia/Kolkata").dt.tz_localize(None)
    return df


def fetch_data(kite, out: Path, days: int = 730) -> dict:
    out = Path(out)
    out.mkdir(parents=True, exist_ok=True)
    fut = _pull(kite, _token(kite, "NIFTY", "FUT"), days, continuous=True)
    spot_tok = kite.ltp(["NSE:NIFTY 50"])["NSE:NIFTY 50"]["instrument_token"]
    vix_tok = kite.ltp(["NSE:INDIA VIX"])["NSE:INDIA VIX"]["instrument_token"]
    spot = _pull(kite, spot_tok, days)
    vix = _pull(kite, vix_tok, days)
    for name, df in (("fut", fut), ("spot", spot), ("vix", vix)):
        df.to_csv(out / f"{name}.csv.gz", index=False)
    return {k: (len(v), v["date"].dt.date.nunique() if len(v) else 0) for k, v in
            (("fut", fut), ("spot", spot), ("vix", vix))}


def load(dirp: Path, source: str = "fut") -> pd.DataFrame:
    """source "fut": near-month futures with real volume (Kite keeps only the current contract: ~2 months).
    source "spot": NIFTY 50 index, ~2 years, but no volume – VWAP becomes the session average of the typical
    price and every volume rule is switched off (those variants then simply produce no trades)."""
    if source == "spot":
        f = pd.read_csv(dirp / "spot.csv.gz", parse_dates=["date"])
        f["volume"] = 1.0
        f["spot"] = f["close"]
    else:
        f = pd.read_csv(dirp / "fut.csv.gz", parse_dates=["date"])
        try:
            sp = pd.read_csv(dirp / "spot.csv.gz", parse_dates=["date"])[["date", "close"]].rename(columns={"close": "spot"})
            f = f.merge(sp, on="date", how="left")
        except FileNotFoundError:
            f["spot"] = np.nan
    f = f[(f["date"].dt.time >= time(9, 15)) & (f["date"].dt.time <= time(15, 29))].copy()
    try:
        v = pd.read_csv(dirp / "vix.csv.gz", parse_dates=["date"])
        vd = v.groupby(v["date"].dt.date)["close"].last()
        f["vix_prev"] = f["date"].dt.date.map(vd.shift(1))
    except FileNotFoundError:
        f["vix_prev"] = np.nan
    f = f.reset_index(drop=True)
    cnt = f.groupby(f["date"].dt.date)["close"].transform("size")
    return f[cnt >= 300].reset_index(drop=True)


# =============================================================== indicators
def _ema(x, n):
    return x.ewm(span=n, adjust=False).mean()


def _rma(x, n):
    return x.ewm(alpha=1 / n, adjust=False).mean()


def _supertrend(h, l, c, n, m):
    tr = np.maximum(h - l, np.maximum(abs(h - np.roll(c, 1)), abs(l - np.roll(c, 1))))
    tr[0] = h[0] - l[0]
    atr = pd.Series(tr).ewm(alpha=1 / n, adjust=False).mean().to_numpy()
    mid = (h + l) / 2
    ub, lb = mid + m * atr, mid - m * atr
    fub, flb = ub.copy(), lb.copy()
    d = np.ones(len(c))
    for i in range(1, len(c)):
        fub[i] = ub[i] if (ub[i] < fub[i - 1] or c[i - 1] > fub[i - 1]) else fub[i - 1]
        flb[i] = lb[i] if (lb[i] > flb[i - 1] or c[i - 1] < flb[i - 1]) else flb[i - 1]
        if d[i - 1] == 1:
            d[i] = -1 if c[i] < flb[i] else 1
        else:
            d[i] = 1 if c[i] > fub[i] else -1
    return d


def prep(df: pd.DataFrame) -> pd.DataFrame:
    d = df.copy()
    o, h, l, c, v = (d[k] for k in ("open", "high", "low", "close", "volume"))
    d["day"] = d["date"].dt.date
    d["tod"] = d["date"].dt.hour * 60 + d["date"].dt.minute            # minutes since midnight
    g = d.groupby("day", sort=False)
    tp = (h + l + c) / 3
    d["vwap"] = (tp * v).groupby(d["day"]).cumsum() / v.groupby(d["day"]).cumsum().replace(0, np.nan)
    dev = (c - d["vwap"])
    d["vwap_sd"] = dev.groupby(d["day"]).transform(lambda s: s.expanding(20).std())
    prevc = c.shift(1)
    tr = pd.concat([h - l, (h - prevc).abs(), (l - prevc).abs()], axis=1).max(axis=1)
    d["tr"] = tr
    d["atr"] = _rma(tr, 14)
    d["atr5"] = _rma(tr, 5)
    d["atr50"] = _rma(tr, 50)
    for n in (9, 20, 50):
        d[f"ema{n}"] = _ema(c, n)
    delta = c.diff()
    up, dn = delta.clip(lower=0), (-delta).clip(lower=0)
    d["rsi"] = 100 - 100 / (1 + _rma(up, 14) / _rma(dn, 14).replace(0, np.nan))
    macd = _ema(c, 12) - _ema(c, 26)
    d["macd_h"] = macd - _ema(macd, 9)
    pdm = (h.diff()).where((h.diff() > -l.diff()) & (h.diff() > 0), 0.0)
    ndm = (-l.diff()).where((-l.diff() > h.diff()) & (-l.diff() > 0), 0.0)
    pdi = 100 * _rma(pdm, 14) / d["atr"]
    ndi = 100 * _rma(ndm, 14) / d["atr"]
    d["pdi"], d["ndi"] = pdi, ndi
    d["adx"] = _rma(100 * (pdi - ndi).abs() / (pdi + ndi).replace(0, np.nan), 14)
    mid, sd = c.rolling(20).mean(), c.rolling(20).std()
    d["bb_up"], d["bb_lo"] = mid + 2 * sd, mid - 2 * sd
    d["bbw"] = (4 * sd / mid)
    d["bbw_rank"] = d["bbw"].rolling(120).rank(pct=True)
    d["kc_mid"] = _ema(c, 20)
    for n in (20, 60):
        d[f"dc_hi{n}"] = h.rolling(n).max().shift(1)
        d[f"dc_lo{n}"] = l.rolling(n).min().shift(1)
    for n in (5, 15, 30):
        d[f"hh{n}"] = h.rolling(n).max().shift(1)
        d[f"ll{n}"] = l.rolling(n).min().shift(1)
    lo14, hi14 = l.rolling(14).min(), h.rolling(14).max()
    d["stk"] = 100 * (c - lo14) / (hi14 - lo14).replace(0, np.nan)
    d["std"] = d["stk"].rolling(3).mean()
    d["willr"] = -100 * (hi14 - c) / (hi14 - lo14).replace(0, np.nan)
    tpm = tp.rolling(20).mean()
    md = tp.rolling(20).apply(lambda x: np.mean(np.abs(x - x.mean())), raw=True)
    d["cci"] = (tp - tpm) / (0.015 * md.replace(0, np.nan))
    d["vavg10"] = v.rolling(10).mean().shift(1)
    d["vx"] = v / d["vavg10"].replace(0, np.nan)
    if float(v.std()) == 0.0:                     # index data: no volume → volume rules never fire
        d["vx"] = np.nan
    d["roc3"] = c - c.shift(3)
    d["body"] = (c - o)
    rng = (h - l).replace(0, np.nan)
    d["pos"] = (c - l) / rng                                          # close position inside the candle
    d["st103"] = _supertrend(h.to_numpy(), l.to_numpy(), c.to_numpy(), 10, 3)
    d["st72"] = _supertrend(h.to_numpy(), l.to_numpy(), c.to_numpy(), 7, 2)
    d["st102"] = _supertrend(h.to_numpy(), l.to_numpy(), c.to_numpy(), 10, 2)
    # ichimoku on 1-min
    d["tenkan"] = (h.rolling(9).max() + l.rolling(9).min()) / 2
    d["kijun"] = (h.rolling(26).max() + l.rolling(26).min()) / 2
    d["senkou_a"] = ((d["tenkan"] + d["kijun"]) / 2).shift(26)
    d["senkou_b"] = ((h.rolling(52).max() + l.rolling(52).min()) / 2).shift(26)
    # 5-minute trend (completed 5-min candles only, mapped back without look-ahead)
    c5 = c.groupby(d["date"].dt.floor("5min")).transform("last")
    is5end = (d["date"].dt.minute % 5 == 4)
    e9_5 = _ema(c[is5end], 9).reindex(d.index).ffill()
    e20_5 = _ema(c[is5end], 20).reindex(d.index).ffill()
    d["trend5"] = np.sign(e9_5 - e20_5)
    del c5
    # session levels (each known only after its window closes)
    for n in (5, 15, 30):
        inwin = d["tod"] < 555 + n
        hi = h.where(inwin).groupby(d["day"]).transform("max")
        lo = l.where(inwin).groupby(d["day"]).transform("min")
        d[f"or{n}_hi"] = hi.where(~inwin)
        d[f"or{n}_lo"] = lo.where(~inwin)
    day_o = g["open"].transform("first")
    d["day_open"] = day_o
    dh, dl, dc = g["high"].max(), g["low"].min(), g["close"].last()
    d["pdh"] = d["day"].map(dh.shift(1))
    d["pdl"] = d["day"].map(dl.shift(1))
    d["pdc"] = d["day"].map(dc.shift(1))
    d["gap"] = day_o - d["pdc"]
    d["dhi"] = h.groupby(d["day"]).cummax().shift(1)
    d["dlo"] = l.groupby(d["day"]).cummin().shift(1)
    d.loc[d["tod"] == 555, ["dhi", "dlo"]] = np.nan
    d["basis"] = c - d["spot"]
    bd = d["basis"].diff(3)
    d["basis_z"] = (bd - bd.rolling(240).mean()) / bd.rolling(240).std()
    wd = d["date"].dt.weekday
    exp_day = np.where(d["day"] >= TUE_EXPIRY_FROM, 1, 3)              # Tue from Sep 2025, Thu before
    d["expiry"] = wd == exp_day
    d["dow"] = wd
    return d


# =============================================================== strategy library
def X(a, b):
    """a crosses above b on this candle."""
    return (a > b) & (a.shift(1) <= b.shift(1))


def first_per_day(sig: pd.Series, day: pd.Series) -> pd.Series:
    return sig & (sig.astype(int).groupby(day).cumsum() == 1)


def families(d: pd.DataFrame) -> list:
    """(family, category, variant, long, short). Variants of one family share its idea; they are not counted as
    separate strategies."""
    c, o, h, l = d["close"], d["open"], d["high"], d["low"]
    vx, atr, day = d["vx"], d["atr"], d["day"]
    green, red = c > o, c < o
    S = []

    def add(fam, cat, var, lo, sh):
        S.append((fam, cat, var, lo.fillna(False).astype(bool), sh.fillna(False).astype(bool)))

    # ---- A. price action
    for n in (5, 15, 30):
        lo, sh = X(c, d[f"or{n}_hi"]), X(-c, -d[f"or{n}_lo"])
        add("Opening range breakout", "Price action", f"OR{n}", first_per_day(lo, day), first_per_day(sh, day))
        add("Opening range breakout", "Price action", f"OR{n} + volume≥1.5×",
            first_per_day(lo & (vx >= 1.5), day), first_per_day(sh & (vx >= 1.5), day))
    lo, sh = X(c, d["pdh"]), X(-c, -d["pdl"])
    add("Previous-day high/low breakout", "Price action", "close through PDH/PDL", lo, sh)
    add("Previous-day high/low breakout", "Price action", "+ volume≥1.5×", lo & (vx >= 1.5), sh & (vx >= 1.5))
    add("Previous-day high/low breakout", "Price action", "close ≥0.2 ATR beyond",
        X(c, d["pdh"] + 0.2 * atr), X(-c, -(d["pdl"] - 0.2 * atr)))
    lo, sh = X(c, d["vwap"]), X(-c, -d["vwap"])
    add("VWAP breakout", "Price action", "close crosses VWAP", lo, sh)
    add("VWAP breakout", "Price action", "+ EMA20 slope agrees", lo & (d["ema20"].diff(3) > 0), sh & (d["ema20"].diff(3) < 0))
    add("VWAP breakout", "Price action", "+ volume≥1.5×", lo & (vx >= 1.5), sh & (vx >= 1.5))
    above = (c > d["vwap"]).astype(int).rolling(10).sum() >= 8
    below = (c < d["vwap"]).astype(int).rolling(10).sum() >= 8
    for tol in (0.1, 0.25):
        add("VWAP rejection", "Price action", f"touch within {tol} ATR",
            above & (l <= d["vwap"] + tol * atr) & (c > d["vwap"]) & green,
            below & (h >= d["vwap"] - tol * atr) & (c < d["vwap"]) & red)
    add("VWAP rejection", "Price action", "touch 0.25 ATR + EMA50 trend",
        above & (l <= d["vwap"] + 0.25 * atr) & (c > d["vwap"]) & green & (c > d["ema50"]),
        below & (h >= d["vwap"] - 0.25 * atr) & (c < d["vwap"]) & red & (c < d["ema50"]))
    for k in (2, 3, 5):                                               # confirmed fractal swing break
        sh_hi = h.rolling(2 * k + 1, center=True).max() == h
        sw_hi = h.where(sh_hi).shift(k).ffill()                      # known k candles later
        sh_lo = l.rolling(2 * k + 1, center=True).min() == l
        sw_lo = l.where(sh_lo).shift(k).ffill()
        add("Market-structure break", "Price action", f"fractal {k}", X(c, sw_hi), X(-c, -sw_lo))
    for n in (15, 30, 60):
        add("Liquidity sweep reversal", "Price action", f"{n}-candle sweep",
            (l < l.rolling(n).min().shift(1)) & (c > l.rolling(n).min().shift(1)) & green,
            (h > h.rolling(n).max().shift(1)) & (c < h.rolling(n).max().shift(1)) & red)
    for n in (5, 15):
        broke_up = (h > d[f"or{n}_hi"]).astype(int).groupby(day).cummax().astype(bool)
        broke_dn = (l < d[f"or{n}_lo"]).astype(int).groupby(day).cummax().astype(bool)
        mid = (d[f"or{n}_hi"] + d[f"or{n}_lo"]) / 2
        add("Failed breakout", "Price action", f"OR{n} failed → fade",
            first_per_day(broke_dn & X(c, mid), day), first_per_day(broke_up & X(-c, -mid), day))
    for k in (1.0, 1.5, 2.0):
        big = d["body"].abs() >= k * atr
        add("Momentum candle", "Price action", f"body ≥{k} ATR, close in top/bottom 20%",
            big & green & (d["pos"] >= 0.8), big & red & (d["pos"] <= 0.2))
    add("Momentum candle", "Price action", "engulfing",
        green & (o <= c.shift(1)) & (c >= o.shift(1)) & red.shift(1, fill_value=False),
        red & (o >= c.shift(1)) & (c <= o.shift(1)) & green.shift(1, fill_value=False))
    rng = h - l
    nr7 = rng.shift(1) == rng.rolling(7).min().shift(1)
    add("Compression → expansion", "Price action", "NR7 break", nr7 & (c > h.shift(1)), nr7 & (c < l.shift(1)))
    inside = (h.shift(1) <= h.shift(2)) & (l.shift(1) >= l.shift(2))
    add("Compression → expansion", "Price action", "inside-bar break", inside & (c > h.shift(1)), inside & (c < l.shift(1)))
    tight = (d["hh5"] - d["ll5"]) <= 2.0 * atr
    add("Compression → expansion", "Price action", "5-candle box ≤2 ATR break",
        tight & (c > d["hh5"]), tight & (c < d["ll5"]))
    for k in (2, 3):
        add("Range expansion", "Price action", f"true range ≥{k} ATR", (d["tr"] >= k * atr.shift(1)) & green,
            (d["tr"] >= k * atr.shift(1)) & red)

    # ---- B. momentum
    for k in (1.5, 2.0, 3.0):
        add("Price velocity", "Momentum", f"3-min move ≥{k} ATR", d["roc3"] >= k * atr, d["roc3"] <= -k * atr)
    for m in (2, 3):
        add("Relative-volume breakout", "Momentum", f"volume ≥{m}× + 20-candle break",
            (vx >= m) & (c > d["dc_hi20"]), (vx >= m) & (c < d["dc_lo20"]))
    vacc = (d["volume"].diff() > 0) & (d["volume"].shift(1).diff() > 0)
    add("Volume acceleration", "Momentum", "rising volume + 3 rising closes",
        vacc & (c.diff() > 0) & (c.shift(1).diff() > 0) & (c.shift(2).diff() > 0),
        vacc & (c.diff() < 0) & (c.shift(1).diff() < 0) & (c.shift(2).diff() < 0))
    box_hi, box_lo = d["hh5"], d["ll5"]
    br_lo = (c > d["vwap"]) & (c > box_hi) & (c > d["or5_hi"]) & (vx >= 1.8) & green & (d["pos"] >= 0.75) & ((box_hi - box_lo) <= 35)
    br_sh = (c < d["vwap"]) & (c < box_lo) & (c < d["or5_lo"]) & (vx >= 1.8) & red & (d["pos"] <= 0.25) & ((box_hi - box_lo) <= 35)
    add("VWAP + box breakout (your Breakout tab)", "Momentum", "all 4 rules + compression", br_lo, br_sh)
    for p in (8, 10, 12):
        add("Momentum burst", "Momentum", f"1-min range ≥{p} pts, close at extreme",
            (rng >= p) & green & (d["pos"] >= 0.75), (rng >= p) & red & (d["pos"] <= 0.25))
    add("Multi-timeframe momentum", "Momentum", "5-min EMA trend + 1-min 5-candle break",
        (d["trend5"] > 0) & X(c, box_hi), (d["trend5"] < 0) & X(-c, -box_lo))
    add("Multi-timeframe momentum", "Momentum", "5-min trend + VWAP side + 15-candle break",
        (d["trend5"] > 0) & (c > d["vwap"]) & X(c, d["hh15"]), (d["trend5"] < 0) & (c < d["vwap"]) & X(-c, -d["ll15"]))
    stack_up = (d["ema9"] > d["ema20"]) & (d["ema20"] > d["ema50"])
    stack_dn = (d["ema9"] < d["ema20"]) & (d["ema20"] < d["ema50"])
    add("Trend-continuation pullback", "Momentum", "EMA stack, touch EMA20, close > EMA9",
        stack_up & (l <= d["ema20"]) & (c > d["ema9"]), stack_dn & (h >= d["ema20"]) & (c < d["ema9"]))
    for t in (75, 80, 85):
        add("Momentum exhaustion fade", "Momentum", f"RSI {t}/{100 - t} + reversal candle",
            (d["rsi"].shift(1) <= 100 - t) & green, (d["rsi"].shift(1) >= t) & red)
    hh20 = c >= c.rolling(20).max()
    ll20 = c <= c.rolling(20).min()
    add("Momentum divergence", "Momentum", "new 20-candle extreme, RSI lower/higher than 20 candles ago",
        ll20 & (d["rsi"] > d["rsi"].shift(20)) & green, hh20 & (d["rsi"] < d["rsi"].shift(20)) & red)
    for t in (20, 25, 30):
        add("ADX momentum", "Momentum", f"ADX >{t} rising + DI cross",
            (d["adx"] > t) & (d["adx"].diff() > 0) & X(d["pdi"], d["ndi"]),
            (d["adx"] > t) & (d["adx"].diff() > 0) & X(d["ndi"], d["pdi"]))
    for t in (55, 60):
        add("RSI acceleration", "Momentum", f"RSI crosses {t}/{100 - t}, +8 in 3 candles",
            X(d["rsi"], pd.Series(t, index=d.index)) & (d["rsi"].diff(3) >= 8),
            X(-d["rsi"], pd.Series(-(100 - t), index=d.index)) & (d["rsi"].diff(3) <= -8))
    mh = d["macd_h"]
    add("MACD histogram", "Momentum", "zero cross", X(mh, mh * 0), X(-mh, mh * 0))
    add("MACD histogram", "Momentum", "3 expanding bars",
        (mh > 0) & (mh.diff() > 0) & (mh.shift(1).diff() > 0) & (mh.shift(2) <= mh.shift(3)),
        (mh < 0) & (mh.diff() < 0) & (mh.shift(1).diff() < 0) & (mh.shift(2) >= mh.shift(3)))

    # ---- C. indicator combinations
    for a, b in ((9, 20), (9, 50), (20, 50)):
        add("EMA crossover", "Indicators", f"EMA {a}/{b}", X(d[f"ema{a}"], d[f"ema{b}"]), X(d[f"ema{b}"], d[f"ema{a}"]))
    for col, nm in (("st103", "10,3"), ("st72", "7,2"), ("st102", "10,2")):
        stv = d[col]
        add("Supertrend flip", "Indicators", f"Supertrend {nm}", (stv == 1) & (stv.shift(1) == -1), (stv == -1) & (stv.shift(1) == 1))
    add("VWAP + EMA", "Indicators", "above VWAP + EMA 9/20 cross", (c > d["vwap"]) & X(d["ema9"], d["ema20"]),
        (c < d["vwap"]) & X(d["ema20"], d["ema9"]))
    add("RSI + volume", "Indicators", "RSI cross 60/40 + volume ≥1.5×",
        X(d["rsi"], pd.Series(60, index=d.index)) & (vx >= 1.5), X(-d["rsi"], pd.Series(-40, index=d.index)) & (vx >= 1.5))
    add("MACD + ADX", "Indicators", "histogram zero cross + ADX >20", X(mh, mh * 0) & (d["adx"] > 20), X(-mh, mh * 0) & (d["adx"] > 20))
    for q in (0.2, 0.1):
        sq = d["bbw_rank"].shift(1) <= q
        add("Bollinger squeeze breakout", "Indicators", f"width in bottom {int(q * 100)}%",
            sq & (c > d["bb_up"]), sq & (c < d["bb_lo"]))
    add("Bollinger mean reversion", "Indicators", "close back inside band → fade",
        X(c, d["bb_lo"]), X(-c, -d["bb_up"]))
    for m in (1.5, 2.0):
        add("Keltner breakout", "Indicators", f"{m} ATR", X(c, d["kc_mid"] + m * atr), X(-c, -(d["kc_mid"] - m * atr)))
    for n in (20, 60):
        add("Donchian breakout", "Indicators", f"{n} candles", X(c, d[f"dc_hi{n}"]), X(-c, -d[f"dc_lo{n}"]))
    exp = d["atr5"] >= 1.5 * d["atr50"]
    add("ATR expansion", "Indicators", "ATR5 ≥1.5× ATR50 + candle direction", exp & X(exp.astype(int), exp.astype(int) * 0) & green,
        exp & X(exp.astype(int), exp.astype(int) * 0) & red)
    add("Stochastic", "Indicators", "%K crosses %D below 20 / above 80",
        X(d["stk"], d["std"]) & (d["stk"] < 20), X(d["std"], d["stk"]) & (d["stk"] > 80))
    add("CCI", "Indicators", "crosses ±100 (momentum)", X(d["cci"], d["cci"] * 0 + 100), X(-d["cci"], d["cci"] * 0 + 100))
    add("CCI", "Indicators", "back inside ±100 (reversal)", X(d["cci"], d["cci"] * 0 - 100), X(-d["cci"], d["cci"] * 0 - 100))
    add("Williams %R", "Indicators", "back out of −80/−20", X(d["willr"], d["willr"] * 0 - 80), X(-d["willr"], d["willr"] * 0 + 20))
    cloud_hi = d[["senkou_a", "senkou_b"]].max(axis=1)
    cloud_lo = d[["senkou_a", "senkou_b"]].min(axis=1)
    add("Ichimoku", "Indicators", "tenkan/kijun cross outside cloud",
        X(d["tenkan"], d["kijun"]) & (c > cloud_hi), X(d["kijun"], d["tenkan"]) & (c < cloud_lo))

    # ---- F. time-based
    t = d["tod"]
    c1 = (t == 555)
    add("First-candle colour", "Time-based", "9:15 candle colour → 9:16", c1 & green, c1 & red)
    c5 = (t == 559)
    first5 = c - d["day_open"]
    add("First-candle colour", "Time-based", "9:15–9:20 colour → 9:20", c5 & (first5 > 0), c5 & (first5 < 0))
    gp = d["gap"] / d["pdc"]
    add("Gap", "Time-based", "gap ≥0.3% → fade at 9:16", c1 & (gp <= -0.003), c1 & (gp >= 0.003))
    add("Gap", "Time-based", "gap ≥0.3% → follow at 9:16", c1 & (gp >= 0.003), c1 & (gp <= -0.003))
    mid_hi = h.where((t >= 660) & (t < 720)).groupby(day).transform("max")
    mid_lo = l.where((t >= 660) & (t < 720)).groupby(day).transform("min")
    win = (t >= 720) & (t <= 810)
    add("Midday breakout", "Time-based", "12:00–13:30 break of 11:00–12:00 range",
        first_per_day(win & X(c, mid_hi), day), first_per_day(win & X(-c, -mid_lo), day))
    aft = t >= 840
    add("Afternoon momentum", "Time-based", "after 14:00, new day high/low",
        first_per_day(aft & X(c, d["dhi"]), day), first_per_day(aft & X(-c, -d["dlo"]), day))
    r30 = c.where(t == 584).groupby(day).transform("max") - d["day_open"]
    at3 = t == 899
    add("Intraday momentum (first 30 min → last 30)", "Time-based", "enter 15:00 in first-30-min direction",
        at3 & (r30 > 0), at3 & (r30 < 0))
    dayret = c - d["day_open"]
    add("Closing-session trend", "Time-based", "14:45 in the direction of the day so far",
        (t == 885) & (dayret > 0.3 * atr * 10), (t == 885) & (dayret < -0.3 * atr * 10))

    # ---- E/G. statistical
    z = (c - d["vwap"]) / d["vwap_sd"]
    for k in (2.0, 2.5):
        add("VWAP z-score fade", "Statistical", f"|z| ≥{k} → fade", X(-z, z * 0 + k) & green, X(z, z * 0 + k) & red)
    bz = d["basis_z"]
    add("Futures–spot basis jump", "Statistical", "3-min basis change z ≥2 → follow futures",
        X(bz, bz * 0 + 2), X(-bz, bz * 0 + 2))
    return S


# =============================================================== trade simulation
@dataclass
class Exit:
    stop: float = 4.5            # option points
    target: float = 9.0
    hold: int = 10               # minutes
    mode: str = "fixed"          # fixed | atr | trail | ema
    delta: float = 0.5
    premium: float = 150.0
    slip_side: float = 0.25      # option points per side
    qty: int = 195
    max_trades: int = 3
    last_entry: int = 910        # 15:10
    eod: int = 920               # 15:20
    skip_expiry: bool = True
    window: tuple = (555, 920)   # entry window, minutes since midnight
    daily_loss: float = 0.0      # ₹; 0 = none


def simulate(d: pd.DataFrame, lo: np.ndarray, sh: np.ndarray, ex: Exit, days_mask=None) -> list:
    o, h, l, c = (d[k].to_numpy() for k in ("open", "high", "low", "close"))
    tod, day = d["tod"].to_numpy(), d["day"].to_numpy()
    atr, ema9 = d["atr"].to_numpy(), d["ema9"].to_numpy()
    expiry = d["expiry"].to_numpy()
    n = len(d)
    sig = np.where(lo, 1, np.where(sh, -1, 0))
    idx = np.flatnonzero(sig)
    trades, busy_until, cur_day, n_today, pnl_today = [], -1, None, 0, 0.0
    w0, w1 = ex.window
    for i in idx:
        if i <= busy_until or i + 1 >= n:
            continue
        if day[i + 1] != day[i] or tod[i] < w0 or tod[i] > min(w1, ex.last_entry):
            continue
        if ex.skip_expiry and expiry[i]:
            continue
        if days_mask is not None and not days_mask[i]:
            continue
        if day[i] != cur_day:
            cur_day, n_today, pnl_today = day[i], 0, 0.0
        if n_today >= ex.max_trades or (ex.daily_loss and pnl_today <= -ex.daily_loss):
            continue
        s = sig[i]
        e = i + 1
        entry = o[e]
        if ex.mode == "atr":
            stop_n, tgt_n = 1.0 * atr[i], 2.0 * atr[i]                  # NIFTY points
        else:
            stop_n, tgt_n = ex.stop / ex.delta, ex.target / ex.delta
        best, res, pts, j = 0.0, None, 0.0, e
        trail = -stop_n
        last, last_j = min(n - 1, e + ex.hold - 1), e
        while j <= last and day[j] == day[e] and tod[j] <= ex.eod:
            last_j = j
            fav = s * ((h[j] if s > 0 else l[j]) - entry)
            adv = s * (entry - (l[j] if s > 0 else h[j]))
            if -adv <= trail:                                         # stop (or trailing stop) first
                res, pts = ("stop" if trail == -stop_n else "trail"), trail
                break
            if ex.mode != "trail" and fav >= tgt_n:
                res, pts = "target", tgt_n
                break
            best = max(best, fav)
            if ex.mode == "trail" and best >= stop_n / 2:
                trail = max(trail, best - stop_n)
            if ex.mode == "ema" and j > e and s * (c[j] - ema9[j]) < 0:
                res, pts = "ema", s * (c[j] - entry)
                break
            j += 1
        if res is None:
            j = last_j
            res, pts = "time", s * (c[j] - entry)
        opt = ex.delta * pts - 2 * ex.slip_side
        net, ch = net_pnl(ex.premium, max(0.05, ex.premium + opt), ex.qty, 0.0)
        trades.append((str(day[i]), int(tod[i]), int(s), res, round(opt, 3), round(net, 2), int(j - e + 1)))
        n_today += 1
        pnl_today += net
        busy_until = j
    return trades


def metrics(tr: list, n_days: int) -> dict:
    if not tr:
        return {"trades": 0}
    net = np.array([t[5] for t in tr])
    wins, losses = net[net > 0], net[net <= 0]
    eq = np.cumsum(net)
    dd = float(np.max(np.maximum.accumulate(np.concatenate([[0], eq]))[1:] - eq)) if len(eq) else 0.0
    streak = mx = 0
    for x in net:
        streak = streak + 1 if x <= 0 else 0
        mx = max(mx, streak)
    by_day = pd.Series(net).groupby([t[0] for t in tr]).sum()
    by_month = pd.Series(net).groupby([t[0][:7] for t in tr]).sum()
    gp, gl = wins.sum(), -losses.sum()
    daily = by_day.reindex(range(0), fill_value=0)
    sharpe = None
    if len(by_day) >= 20:
        full = np.concatenate([by_day.to_numpy(), np.zeros(max(0, n_days - len(by_day)))])
        sharpe = round(float(full.mean() / full.std() * math.sqrt(252)), 2) if full.std() > 0 else None
    del daily
    return {
        "trades": len(tr), "wins": int((net > 0).sum()), "win_pct": round(100 * (net > 0).mean(), 1),
        "avg_win": round(float(wins.mean()), 0) if len(wins) else 0, "avg_loss": round(float(losses.mean()), 0) if len(losses) else 0,
        "pf": round(float(gp / gl), 2) if gl > 0 else None, "exp": round(float(net.mean()), 1),
        "net": round(float(net.sum()), 0), "gross_opt_pts": round(sum(t[4] for t in tr), 1),
        "max_dd": round(dd, 0), "max_losing_streak": mx, "avg_hold_min": round(float(np.mean([t[6] for t in tr])), 1),
        "per_day": round(len(tr) / max(1, n_days), 2), "pos_months_pct": round(100 * float((by_month > 0).mean()), 0),
        "months": len(by_month), "pos_days_pct": round(100 * float((by_day > 0).mean()), 0), "sharpe": sharpe,
        "targets": sum(t[3] == "target" for t in tr), "stops": sum(t[3] in ("stop",) for t in tr),
    }


def split_days(d: pd.DataFrame, frac=0.6):
    days = np.array(sorted(d["day"].unique()))
    cut = days[int(len(days) * frac)]
    return d["day"].to_numpy() < cut, d["day"].to_numpy() >= cut, len(days[days < cut]), len(days[days >= cut]), cut


def monte_carlo(tr: list, n_days: int, runs=5000, horizon=20, seed=7) -> dict:
    """Bootstrap whole trading days (keeps same-day clustering): drawdown and the chance of a losing 20-day block."""
    if not tr:
        return {}
    by_day = pd.Series([t[5] for t in tr]).groupby([t[0] for t in tr]).sum().to_numpy()
    days = np.concatenate([by_day, np.zeros(max(0, n_days - len(by_day)))])
    rng = np.random.default_rng(seed)
    dds, ends, blk = [], [], []
    for _ in range(runs):
        path = rng.choice(days, size=len(days), replace=True)
        eq = np.cumsum(path)
        dds.append(float(np.max(np.maximum.accumulate(np.concatenate([[0], eq]))[1:] - eq)))
        ends.append(float(eq[-1]))
        blk.append(float(rng.choice(days, size=horizon, replace=True).sum()))
    return {"dd_median": round(float(np.median(dds))), "dd_p95": round(float(np.percentile(dds, 95))),
            "end_p5": round(float(np.percentile(ends, 5))), "end_median": round(float(np.median(ends))),
            "p_loss_20d": round(100 * float(np.mean(np.array(blk) < 0)), 1)}


# =============================================================== machine learning
FEATS = ["r1", "r3", "r5", "r15", "vx", "vwap_dev", "day_pos", "tod", "e920", "e2050", "rsi", "adx", "bbw_rank",
         "or15_dist_hi", "or15_dist_lo", "pdh_dist", "pdl_dist", "pos", "atr_ratio", "trend5", "gap_atr", "vix_prev"]


def features(d: pd.DataFrame) -> pd.DataFrame:
    c, atr = d["close"], d["atr"].replace(0, np.nan)
    f = pd.DataFrame(index=d.index)
    for n in (1, 3, 5, 15):
        f[f"r{n}"] = (c - c.shift(n)) / atr
    f["vx"] = d["vx"].clip(0, 10)
    f["vwap_dev"] = (c - d["vwap"]) / atr
    dh = d["high"].groupby(d["day"]).cummax()
    dl = d["low"].groupby(d["day"]).cummin()
    f["day_pos"] = (c - dl) / (dh - dl).replace(0, np.nan)
    f["tod"] = d["tod"]
    f["e920"] = (d["ema9"] - d["ema20"]) / atr
    f["e2050"] = (d["ema20"] - d["ema50"]) / atr
    f["rsi"], f["adx"], f["bbw_rank"], f["pos"], f["trend5"] = d["rsi"], d["adx"], d["bbw_rank"], d["pos"], d["trend5"]
    f["or15_dist_hi"] = (c - d["or15_hi"]) / atr
    f["or15_dist_lo"] = (c - d["or15_lo"]) / atr
    f["pdh_dist"] = (c - d["pdh"]) / atr
    f["pdl_dist"] = (c - d["pdl"]) / atr
    f["atr_ratio"] = d["atr5"] / d["atr50"]
    f["gap_atr"] = d["gap"] / atr
    f["vix_prev"] = d["vix_prev"]
    return f


def labels(d: pd.DataFrame, ex: Exit) -> tuple[np.ndarray, np.ndarray]:
    """1 if a trade entered at the next open would hit target before stop within the hold (long / short)."""
    o, h, l = d["open"].to_numpy(), d["high"].to_numpy(), d["low"].to_numpy()
    day = d["day"].to_numpy()
    n = len(d)
    sn, tn = ex.stop / ex.delta, ex.target / ex.delta
    yl, ys = np.zeros(n), np.zeros(n)
    for i in range(n - 1):
        e = i + 1
        if day[e] != day[i]:
            continue
        entry = o[e]
        for s, y in ((1, yl), (-1, ys)):
            for j in range(e, min(n, e + ex.hold)):
                if day[j] != day[e]:
                    break
                fav = s * ((h[j] if s > 0 else l[j]) - entry)
                adv = s * (entry - (l[j] if s > 0 else h[j]))
                if adv >= sn:
                    break
                if fav >= tn:
                    y[i] = 1
                    break
    return yl, ys


def ml_study(d: pd.DataFrame, ex: Exit, log) -> dict:
    try:
        from sklearn.ensemble import HistGradientBoostingClassifier
        from sklearn.linear_model import LogisticRegression
        from sklearn.metrics import roc_auc_score
        from sklearn.pipeline import make_pipeline
        from sklearn.preprocessing import StandardScaler
        from sklearn.impute import SimpleImputer
    except ImportError as e:
        return {"error": f"scikit-learn not available: {e}"}
    F = features(d)
    yl, ys = labels(d, ex)
    month = d["date"].dt.to_period("M").astype(str).to_numpy()
    months = sorted(set(month))
    ok = (d["tod"] <= ex.last_entry).to_numpy() & (~d["expiry"].to_numpy())
    out = {}
    for name, make in (("logistic", lambda: make_pipeline(SimpleImputer(), StandardScaler(), LogisticRegression(max_iter=300, C=0.5))),
                       ("gbm", lambda: HistGradientBoostingClassifier(max_iter=150, max_depth=4, learning_rate=0.05,
                                                                      min_samples_leaf=200, l2_regularization=1.0))):
        pl, ps = np.full(len(d), np.nan), np.full(len(d), np.nan)
        for k, m in enumerate(months):
            if k < 9:                                                   # at least 9 months of history to learn from
                continue
            tr_mask = np.isin(month, months[:k]) & ok
            te_mask = (month == m) & ok
            if te_mask.sum() == 0:
                continue
            X_tr, X_te = F[tr_mask].to_numpy(), F[te_mask].to_numpy()
            for y, p in ((yl, pl), (ys, ps)):
                mdl = make()
                mdl.fit(np.nan_to_num(X_tr, nan=0.0) if name == "gbm" else X_tr, y[tr_mask])
                p[te_mask] = mdl.predict_proba(np.nan_to_num(X_te, nan=0.0) if name == "gbm" else X_te)[:, 1]
        test = ~np.isnan(pl)
        if test.sum() == 0:
            return {"error": "not enough history for walk-forward ML (needs > 9 months)"}
        res = {"auc_long": round(float(roc_auc_score(yl[test], pl[test])), 3),
               "auc_short": round(float(roc_auc_score(ys[test], ps[test])), 3),
               "base_rate_long": round(float(yl[test].mean()), 3), "base_rate_short": round(float(ys[test].mean()), 3),
               "oos_months": int(len(set(month[test])))}
        base = max(yl[test].mean(), ys[test].mean())
        test_days = len(set(d["day"].to_numpy()[test]))
        for lift in (1.25, 1.5, 2.0):
            thr = base * lift
            lo = test & (pl >= thr) & (pl > ps)
            sh = test & (ps >= thr) & (ps > pl)
            tr = simulate(d, lo, sh, ex)
            res[f"lift{lift}"] = {"thr": round(float(thr), 3), **metrics(tr, test_days)}
        out[name] = res
        log(f"research ml {name} {json.dumps(res)}")
    return out


# =============================================================== the study
def run(dirp: Path, log=print, source: str = "spot", do_ml: bool = True) -> dict:
    t0 = _time.time()
    _log = log
    log = lambda m: _log(m.replace("research ", f"research[{source}] ", 1))
    raw = load(dirp, source)
    d = prep(raw)
    is_m, oos_m, n_is, n_oos, cut = split_days(d)
    n_days = n_is + n_oos
    first, last = str(d["day"].iloc[0]), str(d["day"].iloc[-1])
    R = {"data": {"candles": len(d), "days": n_days, "first": first, "last": last, "split": str(cut),
                  "is_days": n_is, "oos_days": n_oos, "expiry_days": int(d.groupby("day")["expiry"].first().sum())}}
    log(f"research data {json.dumps(R['data'])}")
    lib = families(d)
    R["n_families"] = len({f for f, *_ in lib})
    R["n_variants"] = len(lib)
    base = Exit()                                         # model B: 3 lots, stop 4.5, target 9, 10 min, ATM
    modelA = replace(base, qty=65, stop=0.85, target=1.7, daily_loss=500)
    # ---- stage 1: every variant, standard exits, in-sample vs out-of-sample (non-expiry days)
    rows = []
    for fam, cat, var, lo, sh in lib:
        lo_, sh_ = lo.to_numpy(), sh.to_numpy()
        tr_is = simulate(d, lo_, sh_, base, is_m)
        tr_oos = simulate(d, lo_, sh_, base, oos_m)
        tr_a = simulate(d, lo_, sh_, modelA, oos_m)
        tr_exp = simulate(d, lo_, sh_, replace(base, skip_expiry=False), d["expiry"].to_numpy())
        m_is, m_oos = metrics(tr_is, n_is), metrics(tr_oos, n_oos)
        rows.append({"family": fam, "cat": cat, "var": var, "is": m_is, "oos": m_oos,
                     "A_oos": {k: metrics(tr_a, n_oos).get(k) for k in ("trades", "win_pct", "exp", "net")},
                     "expiry": {k: metrics(tr_exp, R["data"]["expiry_days"]).get(k) for k in ("trades", "win_pct", "exp")}})
        log("research s1 " + json.dumps({"f": fam, "v": var, "is": {k: m_is.get(k) for k in ("trades", "win_pct", "exp", "pf")},
                                          "oos": {k: m_oos.get(k) for k in ("trades", "win_pct", "exp", "pf", "max_dd")},
                                          "A": rows[-1]["A_oos"]["exp"], "x": rows[-1]["expiry"]["exp"]}, ensure_ascii=False))
    R["stage1"] = rows
    pairs = [(r["is"]["exp"], r["oos"]["exp"]) for r in rows if r["is"].get("trades", 0) >= 40 and r["oos"].get("trades", 0) >= 20]
    if len(pairs) >= 10:
        a = pd.Series([p[0] for p in pairs]).rank()
        b = pd.Series([p[1] for p in pairs]).rank()
        R["overfit"] = {"variants": len(pairs), "is_oos_rank_corr": round(float(a.corr(b)), 2),
                        "oos_positive": sum(p[1] > 0 for p in pairs),
                        "top10_is_oos_positive": sum(p[1] > 0 for p in sorted(pairs, reverse=True)[:10])}
        log("research overfit " + json.dumps(R["overfit"]))
    # ---- top 20 by in-sample expectancy (≥ 40 in-sample trades), judged out-of-sample
    elig = [r for r in rows if r["is"].get("trades", 0) >= 40]
    top20 = sorted(elig, key=lambda r: r["is"]["exp"], reverse=True)[:20]
    R["top20"] = [(r["family"], r["var"]) for r in top20]
    # ---- stage 2: top 10 (one variant per family) × exit grid × time window, chosen in-sample
    top10, seen = [], set()
    for r in top20:
        if r["family"] not in seen:
            top10.append(r)
            seen.add(r["family"])
        if len(top10) == 10:
            break
    grid = []
    for stop in (3.0, 4.5):
        for tgt in (4.5, 6.0, 9.0, 13.5):
            for hold in (3, 5, 10, 20):
                grid.append(replace(base, stop=stop, target=tgt, hold=hold))
    for mode in ("atr", "trail", "ema"):
        for hold in (5, 10, 20):
            grid.append(replace(base, mode=mode, hold=hold, target=99.0 if mode != "atr" else base.target))
    windows = {"all day": (555, 920), "morning 9:20–11:00": (560, 660), "afternoon 13:30–15:10": (810, 910)}
    lib_map = {(f, v): (lo, sh) for f, c_, v, lo, sh in lib}
    st2 = []
    for r in top10:
        lo, sh = (x.to_numpy() for x in lib_map[(r["family"], r["var"])])
        best = None
        cells = []
        for wname, w in windows.items():
            for g in grid:
                ex = replace(g, window=w)
                m = metrics(simulate(d, lo, sh, ex, is_m), n_is)
                if m.get("trades", 0) < 30:
                    continue
                cells.append((m["exp"], wname, ex))
                if best is None or m["exp"] > best[0]:
                    best = (m["exp"], wname, ex)
        if best is None:
            continue
        _, wname, ex = best
        tr_oos = simulate(d, lo, sh, ex, oos_m)
        m_oos = metrics(tr_oos, n_oos)
        stress = {f"slip_rt_{s * 2:g}": metrics(simulate(d, lo, sh, replace(ex, slip_side=s), oos_m), n_oos).get("exp")
                  for s in (0.0, 0.5, 1.0)}
        # sensitivity: out-of-sample expectancy of the 8 neighbouring exit settings
        neigh = [metrics(simulate(d, lo, sh, replace(ex, stop=s2, target=t2, hold=h2), oos_m), n_oos).get("exp")
                 for s2 in {ex.stop, 3.0, 4.5} for t2 in {ex.target, 6.0, 9.0} for h2 in {ex.hold, 5, 10}
                 if ex.mode == "fixed" and (s2, t2, h2) != (ex.stop, ex.target, ex.hold)]
        # walk-forward: 120-day train, 40-day test, re-choose exits + window each step
        days = np.array(sorted(d["day"].unique()))
        wf_trades, k = [], 120
        while k < len(days):
            trn = np.isin(d["day"].to_numpy(), days[k - 120:k])
            tst = np.isin(d["day"].to_numpy(), days[k:k + 40])
            bb = None
            for _e, wn, cex in cells:
                m = metrics(simulate(d, lo, sh, cex, trn), 120)
                if m.get("trades", 0) >= 15 and (bb is None or m["exp"] > bb[0]):
                    bb = (m["exp"], cex)
            if bb:
                wf_trades += simulate(d, lo, sh, bb[1], tst)
            k += 40
        wf_days = max(0, len(days) - 120)
        # regimes (out-of-sample): ex-ante = yesterday's India VIX tercile; ex-post day types for diagnosis
        oos_days = d[oos_m].groupby("day").agg(o=("open", "first"), c=("close", "last"), h=("high", "max"),
                                               l=("low", "min"), vix=("vix_prev", "first"))
        oos_days["trend"] = (oos_days["c"] - oos_days["o"]).abs() >= 0.6 * (oos_days["h"] - oos_days["l"])
        rng_q = oos_days["h"].sub(oos_days["l"]).quantile([1 / 3, 2 / 3]).to_list()
        vq = oos_days["vix"].quantile([1 / 3, 2 / 3]).to_list() if oos_days["vix"].notna().any() else [np.nan, np.nan]
        reg = {}
        tdf = pd.DataFrame(tr_oos, columns=["day", "tod", "s", "res", "opt", "net", "hold"])
        if len(tdf):
            tdf["dayd"] = pd.to_datetime(tdf["day"]).dt.date
            j = tdf.join(oos_days, on="dayd")
            j["vol"] = np.where(j["h"] - j["l"] <= rng_q[0], "low-vol day", np.where(j["h"] - j["l"] >= rng_q[1], "high-vol day", "mid-vol day"))
            j["vixb"] = np.where(j["vix"] <= vq[0], "VIX low", np.where(j["vix"] >= vq[1], "VIX high", "VIX mid"))
            for col in ("vol", "vixb"):
                for kk, gg in j.groupby(col):
                    reg[kk] = {"trades": len(gg), "exp": round(float(gg["net"].mean()), 0), "win_pct": round(100 * float((gg["net"] > 0).mean()), 0)}
            for kk, gg in j.groupby("trend"):
                reg["trend day" if kk else "range day"] = {"trades": len(gg), "exp": round(float(gg["net"].mean()), 0),
                                                           "win_pct": round(100 * float((gg["net"] > 0).mean()), 0)}
            for kk, gg in j.groupby("s"):
                reg["CE (long)" if kk > 0 else "PE (short)"] = {"trades": len(gg), "exp": round(float(gg["net"].mean()), 0),
                                                                 "win_pct": round(100 * float((gg["net"] > 0).mean()), 0)}
        item = {"family": r["family"], "var": r["var"], "window": wname,
                "exit": {"mode": ex.mode, "stop": ex.stop, "target": ex.target, "hold": ex.hold},
                "is": metrics(simulate(d, lo, sh, ex, is_m), n_is), "oos": m_oos, "stress": stress,
                "neigh_oos_exp": {"min": min(neigh) if neigh else None, "median": float(np.median(neigh)) if neigh else None,
                                  "positive": sum(x > 0 for x in neigh if x is not None) if neigh else None, "n": len(neigh)},
                "wf": metrics(wf_trades, wf_days), "mc": monte_carlo(wf_trades, wf_days), "regimes": reg}
        st2.append(item)
        log("research s2 " + json.dumps(item, ensure_ascii=False, default=str))
    R["stage2"] = st2
    # ---- weighted score (out-of-sample / walk-forward based)
    def norm(vals, hi_good=True):
        v = np.array([x if x is not None else np.nan for x in vals], dtype=float)
        if np.all(np.isnan(v)) or np.nanmax(v) == np.nanmin(v):
            return np.full(len(v), 0.5)
        z = (v - np.nanmin(v)) / (np.nanmax(v) - np.nanmin(v))
        z = np.nan_to_num(z, nan=0.0)
        return z if hi_good else 1 - z
    if st2:
        W = {"wf_exp": 0.30, "wf_pf": 0.15, "mc_dd95": 0.15, "pos_months": 0.15, "slip1": 0.15, "freq": 0.10}
        cols = {"wf_exp": norm([x["wf"].get("exp") for x in st2]),
                "wf_pf": norm([x["wf"].get("pf") for x in st2]),
                "mc_dd95": norm([x["mc"].get("dd_p95") for x in st2], hi_good=False),
                "pos_months": norm([x["wf"].get("pos_months_pct") for x in st2]),
                "slip1": norm([x["stress"].get("slip_rt_1") for x in st2]),
                "freq": norm([min(x["wf"].get("per_day") or 0, 2) for x in st2])}
        for i, x in enumerate(st2):
            x["score"] = round(100 * sum(W[k] * cols[k][i] for k in W), 1)
        R["weights"] = W
        R["ranking"] = sorted([(x["score"], x["family"], x["var"]) for x in st2], reverse=True)
        log("research ranking " + json.dumps(R["ranking"], ensure_ascii=False))
    # ---- contract selection for the two best (by walk-forward expectancy)
    best2 = sorted(st2, key=lambda x: x["wf"].get("exp") or -1e9, reverse=True)[:2]
    contracts = {"OTM2 (Δ0.30)": (0.30, 60, 0.15), "OTM1 (Δ0.40)": (0.40, 100, 0.20), "ATM (Δ0.50)": (0.50, 150, 0.25),
                 "ITM1 (Δ0.60)": (0.60, 210, 0.30), "ITM2 (Δ0.70)": (0.70, 280, 0.40)}
    R["contracts"] = {}
    for x in best2:
        lo, sh = (y.to_numpy() for y in lib_map[(x["family"], x["var"])])
        e0 = x["exit"]
        stop_n, tgt_n = e0["stop"] / 0.5, e0["target"] / 0.5      # keep the NIFTY-point distances the same
        cres = {}
        for nm, (dl, prem, sl) in contracts.items():
            ex = replace(base, stop=stop_n * dl, target=tgt_n * dl, hold=e0["hold"], mode=e0["mode"], delta=dl,
                         premium=prem, slip_side=sl, window=windows[x["window"]])
            m = metrics(simulate(d, lo, sh, ex, oos_m), n_oos)
            cres[nm] = {k: m.get(k) for k in ("trades", "win_pct", "exp", "pf", "max_dd")}
        R["contracts"][f"{x['family']} – {x['var']}"] = cres
        log("research contracts " + json.dumps({"s": x["family"], "c": cres}, ensure_ascii=False))
    # ---- risk model A on the best two: ₹125 max risk with 1 lot
    R["modelA_best"] = {}
    for x in best2:
        lo, sh = (y.to_numpy() for y in lib_map[(x["family"], x["var"])])
        m = metrics(simulate(d, lo, sh, replace(modelA, window=windows[x["window"]]), oos_m), n_oos)
        R["modelA_best"][x["family"]] = {k: m.get(k) for k in ("trades", "win_pct", "exp", "net", "max_dd")}
    log("research modelA " + json.dumps(R["modelA_best"], ensure_ascii=False))
    # ---- machine learning vs rules
    R["ml"] = ml_study(d, base, log) if do_ml else {}
    R["seconds"] = round(_time.time() - t0)
    log(f"research done in {R['seconds']} s")
    (dirp / f"results_{source}.json").write_text(json.dumps(R, default=str, ensure_ascii=False))
    return R


if __name__ == "__main__":
    import logging
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    lg = logging.getLogger("research")
    emit = lambda s: (lg.info(s), sys.stdout.flush())
    for src in (sys.argv[2] if len(sys.argv) > 2 else "fut,spot").split(","):
        run(Path(sys.argv[1]), log=emit, source=src, do_ml=(src == "spot"))
