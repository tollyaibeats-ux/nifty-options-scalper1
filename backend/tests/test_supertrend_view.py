"""Supertrend view: resampling to 3/5/15-minute candles, closed candles only, direction flips."""
import datetime as dt

import pandas as pd

from app.supertrend_view import candles, summary, view

IST = dt.timezone(dt.timedelta(hours=5, minutes=30))


def bars_rising_then_falling(n=150):
    t0 = dt.datetime(2026, 12, 21, 9, 15, tzinfo=IST)
    out, px = [], 25000.0
    for i in range(n):
        px += 3 if i < 90 else -6
        ts = t0 + dt.timedelta(minutes=i)
        out.append(dict(ts=pd.Timestamp(ts) if i % 2 else ts, open=px - 1, high=px + 2, low=px - 2, close=px, volume=0))
    return out


def test_resample_aligns_to_0915_and_drops_forming_candle():
    b = bars_rising_then_falling(20)
    now = dt.datetime(2026, 12, 21, 9, 34, 30, tzinfo=IST)     # 9:30 5-min candle still forming
    df = candles(b, 5, now)
    assert [t.strftime("%H:%M") for t in df.index] == ["09:15", "09:20", "09:25"]
    assert df.iloc[0]["high"] == max(x["high"] for x in b[:5])


def test_direction_flips_down_after_the_fall():
    b = bars_rising_then_falling()
    now = dt.datetime(2026, 12, 21, 11, 50, tzinfo=IST)
    up = view(b[:90], now, tf=1)
    assert up["ready"] and up["dir"] == "UP" and up["distance"] > 0
    v = view(b, now, tf=1)
    assert v["dir"] == "DOWN" and v["distance"] < 0 and v["since"] and v["since"] > "2026-12-21T10:44"
    assert len(v["candles"]) == 60 and {"o", "h", "l", "c", "st", "d"} <= set(v["candles"][-1])
    s = summary(b, now)
    assert [x["tf"] for x in s] == [1, 3, 5, 15] and s[0]["dir"] == "DOWN"


def test_not_ready_without_enough_candles():
    v = view(bars_rising_then_falling(20), dt.datetime(2026, 12, 21, 9, 40, tzinfo=IST), tf=15)
    assert not v["ready"] and v["candles"] == []
