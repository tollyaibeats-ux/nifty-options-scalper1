"""Tick-level momentum bursts: detector rules and the engine trading them."""
import asyncio
from datetime import datetime, timedelta

import pytest

from app.marketdata import IST, UNDERLYING
from app.models import Tick
from app.momentum import MomentumDetector
from tests.test_engine import feed_ticks, make, tick

T0 = datetime(2026, 12, 7, 10, 0, tzinfo=IST)


def feed(d, prices, start=T0, step=1.0):
    for i, p in enumerate(prices):
        d.add(start + timedelta(seconds=i * step), p)
    return start + timedelta(seconds=(len(prices) - 1) * step)


def test_accelerating_move_is_a_burst():
    d = MomentumDetector(points=12, window_sec=30, recent_sec=10, recent_fraction=0.5, min_ticks=8)
    prices = [24000 + 0.2 * i for i in range(20)] + [24004 + 1.2 * i for i in range(1, 11)]   # speeds up
    end = feed(d, prices)
    b = d.check(end)
    assert b and b.direction == "UP" and b.points >= 12 and b.recent_points >= 0.5 * b.points
    assert d.check(end) is None                               # once per burst


def test_down_burst():
    d = MomentumDetector(points=12)
    prices = [24000 - 0.1 * i for i in range(20)] + [23998 - 1.5 * i for i in range(1, 11)]
    b = d.check(feed(d, prices))
    assert b and b.direction == "DOWN"


def test_slow_drift_is_not_a_burst():
    d = MomentumDetector(points=12)
    prices = [24000 + 0.5 * i for i in range(30)]           # 14.5 pts but evenly spread: no acceleration
    assert d.check(feed(d, prices)) is None


def test_pullback_and_small_moves_are_ignored():
    d = MomentumDetector(points=12)
    prices = [24000 + 1.5 * i for i in range(12)] + [24010]  # spiked then fell back below the high
    assert d.check(feed(d, prices)) is None
    d2 = MomentumDetector(points=12)
    assert d2.check(feed(d2, [24000 + 0.8 * i for i in range(12)])) is None   # < 12 pts


def test_stale_feed_and_new_day_reset():
    d = MomentumDetector(points=12)
    prices = [24000 + 0.2 * i for i in range(20)] + [24004 + 1.2 * i for i in range(1, 11)]
    end = feed(d, prices)
    assert d.check(end + timedelta(seconds=10)) is None       # no decisions on old ticks
    d.add(end + timedelta(days=1), 24100)
    assert d.bursts_today == 0 and len(d.ticks) == 1


# ------------------------------------------------------------------ engine

def _chain(e):
    from app.options import OptionContract
    from datetime import date
    from tests.test_engine import _Chain
    ce = OptionContract("NIFTY26D0824000CE", 8, date(2026, 12, 8), 24000.0, "CE", 65)
    pe = OptionContract("NIFTY26D0824000PE", 9, date(2026, 12, 8), 24000.0, "PE", 65)
    e.feed.chain = _Chain([ce, pe])
    return ce.tradingsymbol


def _burst_ticks(e, base=23990.0):
    prices = [base + 0.2 * i for i in range(20)] + [base + 4 + 1.2 * i for i in range(1, 11)]
    for i, p in enumerate(prices):
        e.feed.clock.t = T0 + timedelta(seconds=i)
        e._on_tick(Tick(e.s.index_symbol, p, 0, e.now()), 0)
    return prices[-1]


@pytest.mark.asyncio
async def test_engine_buys_ce_on_up_burst_and_exits_on_time(tmp_path):
    e, feed_, broker = make(tmp_path)
    e.s = e.s.model_copy(update={"momentum_enabled": True, "momentum_only": True, "momentum_lots": 1,
                                 "momentum_max_hold_sec": 120})
    e.risk.s = e.s
    ce = _chain(e)
    tick(e, ce, 150.0)
    _burst_ticks(e)
    task = asyncio.create_task(feed_ticks(e, ce, [150.0] * 5))
    await e._momentum_tick(e.now())
    await task
    assert e.pos is not None and e.pos.strategy == "MOMO" and e.pos.symbol == ce
    assert abs(e.pos.target - e.pos.entry_price - 8) < 0.06 and abs(e.pos.entry_price - e.pos.stop - 6) < 0.06
    assert e.state()["momentum"]["recent"][0]["action"] == "buying CE"
    e.feed.clock.t += timedelta(seconds=125)
    e._last_sl_check = 1e18
    task = asyncio.create_task(feed_ticks(e, ce, [151.0] * 20))
    await e._monitor(e.now())
    await task
    t = e.store.trades()[-1]
    assert e.pos is None and t.exit_reason == "time_stop" and t.strategy == "MOMO"
    assert e.risk.st.completed_trades == 1 and e.risk.st.manual_trades == 0


@pytest.mark.asyncio
async def test_engine_skips_burst_when_auto_off_or_in_trade(tmp_path):
    e, feed_, broker = make(tmp_path)
    e.s = e.s.model_copy(update={"momentum_enabled": True})
    e.running = False
    _chain(e)
    _burst_ticks(e)
    await e._momentum_tick(e.now())
    assert e.pos is None
    assert e.state()["momentum"]["recent"][0]["action"].startswith("skipped: auto-trading is off")


@pytest.mark.asyncio
async def test_momentum_only_disables_candle_strategies(tmp_path):
    e, feed_, broker = make(tmp_path)
    e.s = e.s.model_copy(update={"momentum_only": True})
    await e._scan(e.now())
    assert "momentum-only" in e.note


# ------------------------------------------------------------------ rule 2: higher high / lower low

def _det():
    return MomentumDetector(points=50, break_points=6, break_window_sec=20, recent_sec=10, recent_fraction=0.5,
                            min_ticks=8)     # rule 1 effectively off (50 pts) to test rule 2 alone


def test_break_of_previous_high_with_momentum():
    d = _det()
    prices = [24000 + 0.1 * i for i in range(12)] + [24001.2 + 1.0 * i for i in range(1, 9)]   # 24009.2
    end = feed(d, prices)
    b = d.check(end, prev_high=24005, prev_low=23950)
    assert b and b.kind == "breakout" and b.direction == "UP" and b.level == 24005


def test_break_of_previous_low_with_momentum():
    d = _det()
    prices = [24000 - 0.1 * i for i in range(12)] + [23998.8 - 1.0 * i for i in range(1, 9)]
    b = d.check(feed(d, prices), prev_high=24050, prev_low=23995)
    assert b and b.kind == "breakout" and b.direction == "DOWN"


def test_no_break_without_momentum_or_level():
    d = _det()
    prices = [24000 + 0.3 * i for i in range(30)]           # drifts through 24005 slowly
    assert d.check(feed(d, prices), prev_high=24005, prev_low=23950) is None
    d2 = _det()
    prices = [24000 + 0.1 * i for i in range(12)] + [24001.2 + 1.0 * i for i in range(1, 9)]
    assert d2.check(feed(d2, prices), prev_high=24020, prev_low=23950) is None      # level not reached
    d3 = _det()
    assert d3.check(feed(d3, prices)) is None                                       # no levels given


def test_old_break_is_not_a_fresh_break():
    d = _det()
    prices = [24010 + 0.1 * i for i in range(12)] + [24011.2 + 1.0 * i for i in range(1, 9)]
    assert d.check(feed(d, prices), prev_high=24005, prev_low=23950) is None        # already above level


@pytest.mark.asyncio
async def test_engine_uses_previous_15min_high(tmp_path):
    e, feed_, broker = make(tmp_path)
    e.s = e.s.model_copy(update={"momentum_enabled": True, "momentum_only": True, "momentum_lots": 1,
                                 "burst_points": 50, "break_points": 6})
    e.risk.s = e.s
    ce = _chain(e)
    e.hub.bars[e.s.index_symbol] = [dict(ts=T0 - timedelta(minutes=15 - i), open=23995, high=24005, low=23990,
                                         close=24000, volume=0) for i in range(15)]
    assert e._prev_extremes(T0) == (24005, 23990)
    tick(e, ce, 150.0)
    prices = [24000 + 0.1 * i for i in range(12)] + [24001.2 + 1.0 * i for i in range(1, 9)]
    for i, p in enumerate(prices):
        e.feed.clock.t = T0 + timedelta(seconds=i)
        e._on_tick(Tick(e.s.index_symbol, p, 0, e.now()), 0)
    task = asyncio.create_task(feed_ticks(e, ce, [150.0] * 5))
    await e._momentum_tick(e.now())
    await task
    rec = e.state()["momentum"]["recent"][0]
    assert rec["kind"] == "breakout" and "higher high" in rec["why"] and e.pos is not None
