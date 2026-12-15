"""Ten independent strategies, evaluated on the NIFTY underlying (futures for
volume, or the index).  BUY signal = bullish -> buy a CE.  SELL signal =
bearish -> buy a PE.  The system never writes (sells) options.

Groups (the market-regime router in filters.py decides which group may trade):
  TREND     A VWAP momentum · C trend pullback · D trend-day continuation · F PDH/PDL break-retest
  BREAKOUT  B opening range breakout · E opening gap · G squeeze breakout
  RANGE     H range edge bounce · I failed breakout trap · J option-chain OI levels

Each strategy is a pure function of the feature row at the last CLOSED 1-minute
bar (plus the previous rows).  No strategy looks at future bars.  Every rule
requires several independent confirmations – no single-indicator entries.

``evaluate(rows, i, symbol, ctx)`` returns a Signal or None, where ``rows`` is
``list(features.itertuples())`` (precomputed once for speed).
"""
from __future__ import annotations

import math
from datetime import time
from typing import Callable, Optional


from ..models import Side, Signal


def _ok(*vals) -> bool:
    return all(v is not None and not (isinstance(v, float) and math.isnan(v)) for v in vals)


def _room(side: Side, r, k_atr: float = 1.0) -> bool:
    """Is there at least k ATR to the nearest opposing level (S/R or PDH/PDL)?"""
    if side is Side.BUY:
        levels = [x for x in (r.res, r.pdh) if _ok(x) and x > r.close]
        return not levels or (min(levels) - r.close) >= k_atr * r.atr
    levels = [x for x in (r.sup, r.pdl) if _ok(x) and x < r.close]
    return not levels or (r.close - max(levels)) >= k_atr * r.atr


def _sig(symbol, name, side, r, stop, score, reason, room=None) -> Signal:
    return Signal(symbol=symbol, strategy=name, side=side, ref_price=float(r.close), stop=round(float(stop), 2),
                  atr=float(r.atr), score=float(score), reason=reason, bar_time=r.Index.to_pydatetime(),
                  room=None if room is None else float(room))


def _rejection_up(r, p) -> bool:
    """Bullish rejection candle: green, closes above the previous high, lower wick ≥ body/2 or engulfing."""
    rng = r.high - r.low
    if rng <= 0 or r.close <= r.open:
        return False
    lower_wick = min(r.open, r.close) - r.low
    return r.close > p.high or (lower_wick >= 0.5 * (r.close - r.open) and (r.close - r.low) / rng >= 0.6)


def _rejection_down(r, p) -> bool:
    rng = r.high - r.low
    if rng <= 0 or r.close >= r.open:
        return False
    upper_wick = r.high - max(r.open, r.close)
    return r.close < p.low or (upper_wick >= 0.5 * (r.open - r.close) and (r.high - r.close) / rng >= 0.6)


def valid_range(r, ctx: dict) -> bool:
    """Two clear levels: ≥2 touches each side, wide enough to pay costs, price inside."""
    if not _ok(r.rng_high, r.rng_low, r.rng_top_touches, r.rng_bot_touches, r.atr):
        return False
    width = r.rng_high - r.rng_low
    return (r.rng_top_touches >= ctx.get("min_touches", 2) and r.rng_bot_touches >= ctx.get("min_touches", 2)
            and width >= ctx.get("min_range_points", 40) and width >= 3 * r.atr
            and r.rng_low - 0.5 * r.atr <= r.close <= r.rng_high + 0.5 * r.atr)


def _min_low(rows, a, b):
    return min(x.low for x in rows[a:b])


def _max_high(rows, a, b):
    return max(x.high for x in rows[a:b])


def strategy_a_vwap_momentum(f: list, i: int, symbol: str, ctx: dict) -> Optional[Signal]:
    """VWAP cross with EMA, volume, 5m-trend and room-to-resistance confirmation."""
    if i < 25:
        return None
    r = f[i]
    p = f[i - 1]
    if not _ok(r.vwap, r.atr, r.rvol, p.vwap):
        return None
    body = abs(r.close - r.open)
    strong = body >= 0.5 * (r.high - r.low) if r.high > r.low else False
    if (p.close <= p.vwap and r.close > r.vwap and r.close > r.open and strong and r.ema9 > r.ema21
            and r.rvol >= ctx.get("rvol_a", 1.5) and r.h_trend == 1 and r.vwm > 0 and _room(Side.BUY, r)):
        stop = min(_min_low(f, i - 1, i + 1), r.vwap) - 0.1 * r.atr
        return _sig(symbol, "A", Side.BUY, r, stop, r.rvol, "VWAP cross up, EMA9>21, 5m up, rvol")
    if (ctx.get("allow_short", True) and p.close >= p.vwap and r.close < r.vwap and r.close < r.open and strong
            and r.ema9 < r.ema21 and r.rvol >= ctx.get("rvol_a", 1.5) and r.h_trend == -1 and r.vwm < 0
            and _room(Side.SELL, r)):
        stop = max(_max_high(f, i - 1, i + 1), r.vwap) + 0.1 * r.atr
        return _sig(symbol, "A", Side.SELL, r, stop, r.rvol, "VWAP cross down, EMA9<21, 5m down, rvol")
    return None


def strategy_b_orb(f: list, i: int, symbol: str, ctx: dict) -> Optional[Signal]:
    """15-minute opening range breakout, 09:30–11:00, with volume + momentum + anti-fakeout checks."""
    if i < 2:
        return None
    r = f[i]
    p = f[i - 1]
    t = r.Index.time()
    if not (time(9, 30) <= t <= time(11, 0)) or not _ok(r.or_high, r.or_low, r.atr, r.rvol):
        return None
    rng = r.high - r.low
    if rng <= 0:
        return None
    close_pos = (r.close - r.low) / rng
    rv = ctx.get("rvol_b", 2.0)
    if (p.close <= r.or_high < r.close and close_pos >= 0.7 and r.rvol >= rv and r.rsi >= 55
            and (r.close - r.or_high) <= 0.5 * r.atr and r.h_trend >= 0 and _room(Side.BUY, r)):
        stop = max(r.low, r.or_high - 0.5 * r.atr) - 0.1 * r.atr
        return _sig(symbol, "B", Side.BUY, r, stop, r.rvol, "ORB up, closes near high, rvol, RSI>55")
    if (ctx.get("allow_short", True) and p.close >= r.or_low > r.close and close_pos <= 0.3 and r.rvol >= rv
            and r.rsi <= 45 and (r.or_low - r.close) <= 0.5 * r.atr and r.h_trend <= 0 and _room(Side.SELL, r)):
        stop = min(r.high, r.or_low + 0.5 * r.atr) + 0.1 * r.atr
        return _sig(symbol, "B", Side.SELL, r, stop, r.rvol, "ORB down, closes near low, rvol, RSI<45")
    return None


def strategy_c_pullback(f: list, i: int, symbol: str, ctx: dict) -> Optional[Signal]:
    """Established trend, pullback to VWAP/EMA9, then a confirmation candle."""
    if i < 25:
        return None
    r = f[i]
    p = f[i - 1]
    w = f[i - 3:i]
    if not _ok(r.vwap, r.atr):
        return None
    tol = 0.2 * r.atr
    up = r.ema9 > r.ema21 and r.close > r.vwap and r.st_dir == 1 and r.h_trend == 1
    dn = r.ema9 < r.ema21 and r.close < r.vwap and r.st_dir == -1 and r.h_trend == -1
    if up:
        touched = any(x.low <= x.ema9 + tol or x.low <= x.vwap + tol for x in w)
        held = all(x.close > x.vwap - tol for x in w)
        if touched and held and r.close > r.open and r.close > p.high and 40 <= r.rsi <= 65 and _room(Side.BUY, r):
            stop = min(x.low for x in w) - 0.1 * r.atr
            return _sig(symbol, "C", Side.BUY, r, stop, 1.0, "Uptrend pullback to EMA9/VWAP + confirmation")
    if dn and ctx.get("allow_short", True):
        touched = any(x.high >= x.ema9 - tol or x.high >= x.vwap - tol for x in w)
        held = all(x.close < x.vwap + tol for x in w)
        if touched and held and r.close < r.open and r.close < p.low and 35 <= r.rsi <= 60 and _room(Side.SELL, r):
            stop = max(x.high for x in w) + 0.1 * r.atr
            return _sig(symbol, "C", Side.SELL, r, stop, 1.0, "Downtrend pullback to EMA9/VWAP + confirmation")
    return None


def strategy_d_momentum(f: list, i: int, symbol: str, ctx: dict) -> Optional[Signal]:
    """Trend-day continuation: 10-bar breakout when the underlying is strongly up/down
    on the day (``min_rs``), not chasing extended candles."""
    if i < 25:
        return None
    r = f[i]
    if not _ok(r.hh10, r.ll10, r.atr, r.rvol):
        return None
    idx_ret = ctx.get("index_day_ret", 0.0)
    rs = r.day_ret - idx_ret
    min_rs = ctx.get("min_rs", 0.005)
    rng = r.high - r.low
    if (rs >= min_rs and r.close > r.hh10 and r.rvol >= 1.5 and r.ema9 > r.ema21 and r.close > r.vwap
            and r.h_trend == 1 and (r.close - r.ema9) <= 1.0 * r.atr and rng <= 2 * r.atr and _room(Side.BUY, r)):
        stop = min(r.ema9, _min_low(f, i - 2, i + 1)) - 0.2 * r.atr
        return _sig(symbol, "D", Side.BUY, r, stop, rs * 100, f"RS +{rs*100:.2f}% vs index, 10-bar breakout")
    if (ctx.get("allow_short", True) and rs <= -min_rs and r.close < r.ll10 and r.rvol >= 1.5 and r.ema9 < r.ema21
            and r.close < r.vwap and r.h_trend == -1 and (r.ema9 - r.close) <= 1.0 * r.atr and rng <= 2 * r.atr
            and _room(Side.SELL, r)):
        stop = max(r.ema9, _max_high(f, i - 2, i + 1)) + 0.2 * r.atr
        return _sig(symbol, "D", Side.SELL, r, stop, -rs * 100, f"RS {rs*100:.2f}% vs index, 10-bar breakdown")
    return None


def strategy_e_opening_gap(f: list, i: int, symbol: str, ctx: dict) -> Optional[Signal]:
    """Opening gap: classify the open (gap up / gap down / flat), wait for the
    settle period, then trade continuation ("gap and go") or failure ("gap fill").

    * gap up  & holding above the open and VWAP, breaking the settle high  -> bullish
    * gap up  & failing below the open and VWAP, breaking the settle low   -> bearish (gap fill)
    * gap down: mirror image
    * flat open: break of the settle range in the direction of VWAP
    * skip if the settle range is tiny (no energy) or huge (chaos)
    """
    if i < 2:
        return None
    r = f[i]
    t = r.Index.time()
    settle = ctx.get("open_settle_minutes", 2)
    start = time(9, 15 + settle)
    if not (start <= t <= ctx.get("open_window_end", time(9, 45))):
        return None
    if not _ok(r.os_high, r.os_low, r.prev_close, r.gap_pct, r.atr, r.vwap):
        return None
    p = f[i - 1]
    day_open = r.day_open
    rng = r.os_high - r.os_low
    if rng < 0.5 * r.atr * settle ** 0.5 or rng > 4.0 * r.atr * settle ** 0.5:
        return None
    gap = r.gap_pct
    gmin = ctx.get("gap_min_pct", 0.30) / 100
    kind = "up" if gap >= gmin else "down" if gap <= -gmin else "flat"
    bull_break = p.close <= r.os_high < r.close and r.close > r.open
    bear_break = p.close >= r.os_low > r.close and r.close < r.open
    if bull_break and r.close > r.vwap and (kind == "up" and r.close > day_open or kind == "down" and r.close > day_open
                                             or kind == "flat"):
        label = {"up": "gap-up & go", "down": "gap-down fill", "flat": "flat open, range break up"}[kind]
        stop = max(r.os_low, r.vwap - 0.3 * r.atr) - 0.1 * r.atr
        return _sig(symbol, "E", Side.BUY, r, stop, 2.0, f"{label} ({gap*100:+.2f}%)")
    if bear_break and r.close < r.vwap and (kind == "down" and r.close < day_open or kind == "up" and r.close < day_open
                                             or kind == "flat"):
        label = {"down": "gap-down & go", "up": "gap-up fill", "flat": "flat open, range break down"}[kind]
        stop = min(r.os_high, r.vwap + 0.3 * r.atr) + 0.1 * r.atr
        return _sig(symbol, "E", Side.SELL, r, stop, 2.0, f"{label} ({gap*100:+.2f}%)")
    return None


def strategy_f_pdh_pdl_retest(f: list, i: int, symbol: str, ctx: dict) -> Optional[Signal]:
    """Previous-day high/low break and retest: price closed beyond PDH earlier, came back
    to test it (within 0.3 ATR) and a confirmation candle now closes away from it."""
    if i < 30:
        return None
    r, p = f[i], f[i - 1]
    if not _ok(r.atr, r.vwap):
        return None
    tol = 0.3 * r.atr
    recent = f[i - 3:i + 1]
    if (_ok(r.pdh, r.broke_pdh) and r.broke_pdh >= 1 and any(abs(x.low - r.pdh) <= tol for x in recent) and all(x.close > r.pdh - tol for x in recent)
            and r.close > r.pdh and r.close > r.vwap and r.close > r.open and r.close > p.high and r.ema9 > r.ema21):
        stop = min(_min_low(f, i - 3, i + 1), r.pdh - 0.5 * r.atr) - 0.1 * r.atr
        return _sig(symbol, "F", Side.BUY, r, stop, 1.5, f"PDH {r.pdh:.0f} broken and retested")
    if (_ok(r.pdl, r.broke_pdl) and r.broke_pdl >= 1 and any(abs(x.high - r.pdl) <= tol for x in recent) and all(x.close < r.pdl + tol for x in recent)
            and r.close < r.pdl and r.close < r.vwap and r.close < r.open and r.close < p.low and r.ema9 < r.ema21):
        stop = max(_max_high(f, i - 3, i + 1), r.pdl + 0.5 * r.atr) + 0.1 * r.atr
        return _sig(symbol, "F", Side.SELL, r, stop, 1.5, f"PDL {r.pdl:.0f} broken and retested")
    return None


def strategy_g_squeeze(f: list, i: int, symbol: str, ctx: dict) -> Optional[Signal]:
    """Volatility squeeze breakout: bands compressed in the last few bars, then a wide-range
    candle breaks the 10-bar high/low on above-average volume."""
    if i < 30:
        return None
    r = f[i]
    if not _ok(r.sq_recent, r.hh10, r.ll10, r.atr, r.rvol) or r.sq_recent < 1:
        return None
    rng = r.high - r.low
    if rng < 1.2 * r.atr or r.rvol < ctx.get("rvol_g", 1.3):
        return None
    if r.close > r.hh10 and (r.close - r.low) / rng >= 0.7:
        stop = max(r.ll10, r.close - 2.0 * r.atr) - 0.1 * r.atr
        return _sig(symbol, "G", Side.BUY, r, stop, 1.8, "squeeze breakout up")
    if r.close < r.ll10 and (r.high - r.close) / rng >= 0.7:
        stop = min(r.hh10, r.close + 2.0 * r.atr) + 0.1 * r.atr
        return _sig(symbol, "G", Side.SELL, r, stop, 1.8, "squeeze breakout down")
    return None


def strategy_h_range_bounce(f: list, i: int, symbol: str, ctx: dict) -> Optional[Signal]:
    """Range edge bounce: inside a valid two-level range, buy CE off the bottom quarter
    after a bullish rejection candle; buy PE off the top quarter after a bearish one."""
    if i < 2:
        return None
    r, p = f[i], f[i - 1]
    if not valid_range(r, ctx):
        return None
    width = r.rng_high - r.rng_low
    zone = 0.25 * width
    if min(r.low, p.low) <= r.rng_low + zone and r.close > r.rng_low and _rejection_up(r, p) and r.rsi < 55:
        stop = min(r.low, p.low, r.rng_low) - 0.3 * r.atr
        return _sig(symbol, "H", Side.BUY, r, stop, 1.2, f"bounce off range low {r.rng_low:.0f}",
                    room=r.rng_high - r.close)
    if max(r.high, p.high) >= r.rng_high - zone and r.close < r.rng_high and _rejection_down(r, p) and r.rsi > 45:
        stop = max(r.high, p.high, r.rng_high) + 0.3 * r.atr
        return _sig(symbol, "H", Side.SELL, r, stop, 1.2, f"rejected at range high {r.rng_high:.0f}",
                    room=r.close - r.rng_low)
    return None


def strategy_i_failed_breakout(f: list, i: int, symbol: str, ctx: dict) -> Optional[Signal]:
    """Failed breakout trap: in the last 1–3 bars price CLOSED outside the range, now it
    closes back inside with a strong candle -> trade back toward the other side."""
    if i < 4:
        return None
    r, p = f[i], f[i - 1]
    if not valid_range(r, {**ctx, "min_touches": 2}):
        return None
    prev = f[i - 3:i]
    if any(x.close > r.rng_high for x in prev) and r.close < r.rng_high and _rejection_down(r, p):
        stop = max(x.high for x in prev + [r]) + 0.2 * r.atr
        return _sig(symbol, "I", Side.SELL, r, stop, 1.6, f"failed breakout above {r.rng_high:.0f}",
                    room=r.close - r.rng_low)
    if any(x.close < r.rng_low for x in prev) and r.close > r.rng_low and _rejection_up(r, p):
        stop = min(x.low for x in prev + [r]) - 0.2 * r.atr
        return _sig(symbol, "I", Side.BUY, r, stop, 1.6, f"failed breakdown below {r.rng_low:.0f}",
                    room=r.rng_high - r.close)
    return None


def strategy_j_oi_levels(f: list, i: int, symbol: str, ctx: dict) -> Optional[Signal]:
    """Option-chain OI levels (LIVE ONLY – needs ctx['oi_support'] / ctx['oi_resistance']):
    the strike with the most put OI below price acts as support, the strike with the
    most call OI above price as resistance.  Trade rejections at those levels."""
    sup, res = ctx.get("oi_support"), ctx.get("oi_resistance")
    if i < 2 or sup is None or res is None or res <= sup:
        return None
    r, p = f[i], f[i - 1]
    if not _ok(r.atr):
        return None
    # futures trade at a premium to spot; ctx['basis'] converts strike levels into futures terms
    sup_f, res_f = sup + ctx.get("basis", 0.0), res + ctx.get("basis", 0.0)
    near = max(0.5 * r.atr, 8.0)
    if min(r.low, p.low) <= sup_f + near and r.close > sup_f and _rejection_up(r, p):
        stop = min(r.low, p.low, sup_f) - 0.5 * r.atr
        return _sig(symbol, "J", Side.BUY, r, stop, 1.3, f"bounce at put-OI support {sup:.0f}", room=res_f - r.close)
    if max(r.high, p.high) >= res_f - near and r.close < res_f and _rejection_down(r, p):
        stop = max(r.high, p.high, res_f) + 0.5 * r.atr
        return _sig(symbol, "J", Side.SELL, r, stop, 1.3, f"rejected at call-OI resistance {res:.0f}",
                    room=r.close - sup_f)
    return None


# ----------------------------------------------------------------------------- price action

def _pin_bull(r) -> bool:
    """Hammer / bullish pin bar: long lower wick (≥ 2× body, ≥ 55% of the range), closes in the top 40%."""
    rng = r.high - r.low
    if rng <= 0:
        return False
    body = abs(r.close - r.open)
    lower = min(r.open, r.close) - r.low
    return lower >= 2 * max(body, 0.05 * rng) and lower >= 0.55 * rng and (r.close - r.low) / rng >= 0.6


def _pin_bear(r) -> bool:
    rng = r.high - r.low
    if rng <= 0:
        return False
    body = abs(r.close - r.open)
    upper = r.high - max(r.open, r.close)
    return upper >= 2 * max(body, 0.05 * rng) and upper >= 0.55 * rng and (r.high - r.close) / rng >= 0.6


def _engulf_bull(r, p) -> bool:
    return p.close < p.open and r.close > r.open and r.close >= p.open and r.open <= p.close and \
        (r.close - r.open) > (p.open - p.close)


def _engulf_bear(r, p) -> bool:
    return p.close > p.open and r.close < r.open and r.close <= p.open and r.open >= p.close and \
        (r.open - r.close) > (p.close - p.open)


def key_levels(r, step: int = 100) -> list[tuple[float, str]]:
    """Levels price-action traders watch: VWAP, yesterday's high/low, the opening range,
    pivot support/resistance, and round NIFTY numbers (every 100 points)."""
    lv = [(r.vwap, "VWAP"), (r.pdh, "PDH"), (r.pdl, "PDL"), (r.or_high, "OR high"), (r.or_low, "OR low"),
          (r.res, "resistance"), (r.sup, "support")]
    base = math.floor(r.close / step) * step
    lv += [(base, f"{base:.0f}"), (base + step, f"{base + step:.0f}")]
    return [(v, n) for v, n in lv if _ok(v)]


def strategy_k_level_rejection(f: list, i: int, symbol: str, ctx: dict) -> Optional[Signal]:
    """Price action: a rejection candle (pin bar or engulfing) exactly AT a key level.

    Bullish: the candle's low tags a level from above (within 0.25 ATR), it closes back
    above the level, and it is a hammer/pin bar or a bullish engulfing bar.  Bearish: mirror.
    Stop: beyond the rejection wick.  The regime router only lets it trade WITH the trend
    (or either way inside a clear range).
    """
    if i < 2:
        return None
    r, p = f[i], f[i - 1]
    if not _ok(r.atr) or r.atr <= 0 or (r.high - r.low) < 0.6 * r.atr:   # tiny candles carry no message
        return None
    tol = 0.25 * r.atr
    levels = key_levels(r, ctx.get("round_step", 100))
    if _pin_bull(r) or _engulf_bull(r, p):
        low = min(r.low, p.low) if _engulf_bull(r, p) else r.low
        hits = [(v, n) for v, n in levels if low - tol <= v <= low + tol and r.close > v]
        if hits:
            v, n = max(hits, key=lambda x: x[0])
            stop = low - 0.15 * r.atr
            kind = "pin bar" if _pin_bull(r) else "bullish engulfing"
            return _sig(symbol, "K", Side.BUY, r, stop, 1.7, f"{kind} rejecting {n} {v:.0f}")
    if _pin_bear(r) or _engulf_bear(r, p):
        high = max(r.high, p.high) if _engulf_bear(r, p) else r.high
        hits = [(v, n) for v, n in levels if high - tol <= v <= high + tol and r.close < v]
        if hits:
            v, n = min(hits, key=lambda x: x[0])
            stop = high + 0.15 * r.atr
            kind = "pin bar" if _pin_bear(r) else "bearish engulfing"
            return _sig(symbol, "K", Side.SELL, r, stop, 1.7, f"{kind} rejecting {n} {v:.0f}")
    return None


def strategy_l_inside_bar(f: list, i: int, symbol: str, ctx: dict) -> Optional[Signal]:
    """Price action: inside-bar breakout in the trend direction.

    Bar i-2 is the 'mother' bar, bar i-1 sits completely inside it (a pause), and bar i
    closes beyond the mother bar's high (bullish) or low (bearish) with a solid body.
    Stop: the other side of the inside bar.  Trend group: only with the 5-min trend.
    """
    if i < 3:
        return None
    m, ib, r = f[i - 2], f[i - 1], f[i]
    if not _ok(r.atr) or r.atr <= 0:
        return None
    mrng = m.high - m.low
    if mrng < 0.8 * r.atr or not (ib.high <= m.high and ib.low >= m.low) or (ib.high - ib.low) > 0.7 * mrng:
        return None
    rng = r.high - r.low
    if rng <= 0 or abs(r.close - r.open) < 0.5 * rng:
        return None
    if r.close > m.high and r.close > r.open and r.close - m.high <= 0.6 * r.atr:
        return _sig(symbol, "L", Side.BUY, r, ib.low - 0.1 * r.atr, 1.6, "inside-bar breakout up")
    if r.close < m.low and r.close < r.open and m.low - r.close <= 0.6 * r.atr:
        return _sig(symbol, "L", Side.SELL, r, ib.high + 0.1 * r.atr, 1.6, "inside-bar breakout down")
    return None


STRATEGIES: dict[str, Callable] = {
    "A": strategy_a_vwap_momentum,
    "B": strategy_b_orb,
    "C": strategy_c_pullback,
    "D": strategy_d_momentum,
    "E": strategy_e_opening_gap,
    "F": strategy_f_pdh_pdl_retest,
    "G": strategy_g_squeeze,
    "H": strategy_h_range_bounce,
    "I": strategy_i_failed_breakout,
    "J": strategy_j_oi_levels,
    "K": strategy_k_level_rejection,
    "L": strategy_l_inside_bar,
}

GROUPS = {"A": "trend", "C": "trend", "D": "trend", "F": "trend",
          "B": "breakout", "E": "breakout", "G": "breakout",
          "H": "range", "I": "range", "J": "range",
          "K": "level", "L": "trend"}   # level: with the trend, or either way inside a range

NAMES = {"A": "VWAP Momentum Breakout", "B": "Opening Range Breakout",
         "C": "Trend Pullback", "D": "Momentum Continuation", "E": "Opening Gap",
         "F": "PDH/PDL Break & Retest", "G": "Squeeze Breakout", "H": "Range Edge Bounce",
         "I": "Failed Breakout Trap", "J": "Option-Chain OI Levels",
         "K": "Price Action: Rejection at Key Level", "L": "Price Action: Inside-Bar Breakout", "MANUAL": "Manual entry", "SCALP": "Quick scalp",
         "MOMO": "Momentum burst (tick level)"}


def scan(f: list, i: int, symbol: str, enabled: list[str], ctx: dict) -> tuple[Optional[Signal], str]:
    """Run enabled strategies on one symbol. Conflicting directions => no trade."""
    sigs = [s for k in enabled if (s := STRATEGIES[k](f, i, symbol, ctx)) is not None]
    if not sigs:
        return None, ""
    if len({s.side for s in sigs}) > 1:
        return None, "contradictory signals"
    return max(sigs, key=lambda s: s.score), ""
