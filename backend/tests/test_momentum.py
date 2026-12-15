"""Tick-level momentum bursts: detector rules and the engine trading them."""
import asyncio
from datetime import datetime, timedelta

import pytest

from app.marketdata import IST, UNDERLYING
from app.models import Tick
from app.momentum import Levels, MomentumDetector, PriceWindow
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


# ------------------------------------------------------------------ rule 2: higher high / lower low

def _det():
    return MomentumDetector(points=50, break_points=6, break_window_sec=20, recent_sec=10, recent_fraction=0.5,
                            min_ticks=8)     # rule 1 effectively off (50 pts) to test rule 2 alone


def test_break_of_previous_high_with_momentum():
    d = _det()
    prices = [24000 + 0.1 * i for i in range(12)] + [24001.2 + 1.0 * i for i in range(1, 9)]   # 24009.2
    end = feed(d, prices)
    b = d.check(end, Levels(24005, 23950))
    assert b and b.kind == "breakout" and b.direction == "UP" and b.level == 24005


def test_break_of_previous_low_with_momentum():
    d = _det()
    prices = [24000 - 0.1 * i for i in range(12)] + [23998.8 - 1.0 * i for i in range(1, 9)]
    b = d.check(feed(d, prices), Levels(24050, 23995))
    assert b and b.kind == "breakout" and b.direction == "DOWN"


def test_no_break_without_momentum_or_level():
    d = _det()
    prices = [24000 + 0.3 * i for i in range(30)]           # drifts through 24005 slowly
    assert d.check(feed(d, prices), Levels(24005, 23950)) is None
    d2 = _det()
    prices = [24000 + 0.1 * i for i in range(12)] + [24001.2 + 1.0 * i for i in range(1, 9)]
    assert d2.check(feed(d2, prices), Levels(24020, 23950)) is None      # level not reached
    d3 = _det()
    assert d3.check(feed(d3, prices)) is None                                       # no levels given


def test_old_break_is_not_a_fresh_break():
    d = _det()
    prices = [24010 + 0.1 * i for i in range(12)] + [24011.2 + 1.0 * i for i in range(1, 9)]
    assert d.check(feed(d, prices), Levels(24005, 23950)) is None        # already above level




def test_breakout_of_call_oi_wall_and_label():
    d = _det()
    prices = [24090 + 0.1 * i for i in range(12)] + [24091.2 + 1.0 * i for i in range(1, 9)]   # 24099.2 → 24099.2
    prices += [24101.5]
    b = d.check(feed(d, prices), Levels(call_wall=24100, put_wall=23900))
    assert b and b.kind == "breakout" and b.level_name == "call OI wall" and "call OI wall 24100" in b.describe()


def test_rejection_at_call_oi_wall():
    d = _det()
    up = [24088 + 0.5 * i for i in range(20)]                       # drifts up to 24097.5 (within 3 of 24100)
    down = [24097.5 - 0.3, 24097.0, 24096.0, 24094.5, 24092.5, 24091.0]   # falls back 6.5 pts, speeding up
    b = d.check(feed(d, up + down), Levels(call_wall=24100, put_wall=23900))
    assert b and b.kind == "reject" and b.direction == "DOWN" and b.level_name == "call OI wall"


def test_rejection_at_put_oi_wall():
    d = _det()
    dn = [23912 - 0.5 * i for i in range(20)]                       # 23902.5, within 3 of 23900
    up = [23902.8, 23903.3, 23904.3, 23905.8, 23907.8, 23909.3]
    b = d.check(feed(d, dn + up), Levels(call_wall=24100, put_wall=23900))
    assert b and b.kind == "reject" and b.direction == "UP"


def test_price_window_change():
    w = PriceWindow(60)
    for i in range(12):
        w.add(T0 + timedelta(seconds=i), 100 + i * 0.5)
    assert abs(w.change(10) - 5.0) < 1e-9
    assert w.change(10, T0 + timedelta(seconds=30)) is None          # stale
    w2 = PriceWindow(60)
    w2.add(T0, 100)
    w2.add(T0 + timedelta(seconds=2), 101)
    assert w2.change(10) is None                                     # window not covered yet


# ------------------------------------------------------------------ engine

def _chain(e):
    from app.options import OptionContract
    from datetime import date
    from tests.test_engine import _Chain
    cs = [OptionContract(f"NIFTY26D08{k}{t}", 100 + i, date(2026, 12, 8), float(k), t, 65)
          for i, (k, t) in enumerate([(23950, "CE"), (24000, "CE"), (24000, "PE"), (24050, "PE")])]
    e.feed.chain = _Chain(cs)
    return {c.strike: c.tradingsymbol for c in cs if c.opt_type == "CE"}, \
           {c.strike: c.tradingsymbol for c in cs if c.opt_type == "PE"}


def _run_burst(e, opt_sym, opt_start=100.0, fut=True, opt_rise=0.25, base=23990.0, direction=1):
    """30 s: slow then fast NIFTY move; futures follow; the option premium rises with it."""
    for i in range(30):
        e.feed.clock.t = T0 + timedelta(seconds=i)
        p = base + direction * (0.2 * i if i < 20 else 4 + 1.2 * (i - 19))
        e._on_tick(Tick(e.s.index_symbol, round(p, 2), 0, e.now()), 0)
        if fut:
            e._on_tick(Tick(UNDERLYING, round(p + 20, 2), 0, e.now()), 0)
        px = round(opt_start + opt_rise * i, 2)
        e._on_tick(Tick(opt_sym, px, 0, e.now(), bid=round(px - 0.05, 2), ask=round(px + 0.05, 2)), 0)
    return p


def _mk(tmp_path, **upd):
    e, f, b = make(tmp_path)
    e.s = e.s.model_copy(update={"momentum_enabled": True, "momentum_only": True, "momentum_lots": 1,
                                 "max_premium": 400, "min_premium": 40, **upd})
    e.risk.s = e.s
    return e, f, b


async def _tick_and_fill(e, sym):
    task = asyncio.create_task(feed_ticks(e, sym, [e.hub.last_tick[sym].ltp] * 5))
    await e._momentum_tick(e.now())
    await task


@pytest.mark.asyncio
async def test_engine_buys_itm_ce_on_confirmed_burst(tmp_path):
    e, *_ = _mk(tmp_path)
    ces, pes = _chain(e)
    _run_burst(e, ces[24000.0], opt_start=110)
    e._on_tick(Tick(ces[23950.0], 140.0, 0, e.now(), bid=139.95, ask=140.05), 0)   # 1-ITM quote, no history
    await _tick_and_fill(e, ces[23950.0])
    rec = e.state()["momentum"]["recent"][0]
    assert e.pos is not None and e.pos.strategy == "MOMO", rec
    assert e.pos.symbol == ces[23950.0]                       # AUTO picks 1 strike in-the-money
    assert rec["score"] >= 70 and any("futures agree" in c for c in rec["checks"])
    assert "fast move up" in rec["why"]


@pytest.mark.asyncio
async def test_engine_skips_when_futures_and_option_disagree(tmp_path):
    e, *_ = _mk(tmp_path, momentum_strike="ATM")
    ces, pes = _chain(e)
    _run_burst(e, ces[24000.0], fut=False, opt_rise=0.0)     # option premium flat, no futures data
    for i in range(30):                                       # futures go the other way
        e.fut_win.add(T0 + timedelta(seconds=i), 24010 - 0.3 * i)
    await e._momentum_tick(e.now())
    rec = e.state()["momentum"]["recent"][0]
    assert e.pos is None and rec["action"].startswith("skipped: score"), rec


@pytest.mark.asyncio
async def test_engine_skips_on_expiry_day_and_wide_spread(tmp_path):
    e, *_ = _mk(tmp_path, momentum_strike="ATM")
    ces, pes = _chain(e)
    e.feed.clock.t = datetime(2026, 12, 8, 10, 0, tzinfo=IST)            # Tuesday = expiry
    global T0
    old = T0
    T0 = e.feed.clock.t
    try:
        _run_burst(e, ces[24000.0])
        await e._momentum_tick(e.now())
        assert e.state()["momentum"]["recent"][0]["action"] == "skipped: expiry day – momentum entries off"
    finally:
        T0 = old
    (tmp_path / "b").mkdir()
    e2, *_ = _mk(tmp_path / "b", momentum_strike="ATM")
    ces2, _ = _chain(e2)
    _run_burst(e2, ces2[24000.0])
    e2._on_tick(Tick(ces2[24000.0], 117.0, 0, e2.now(), bid=115.0, ask=119.0), 0)   # 3.4% spread
    await e2._momentum_tick(e2.now())
    assert "spread" in e2.state()["momentum"]["recent"][0]["action"]


@pytest.mark.asyncio
async def test_momentum_trade_exits_on_time_fade_and_journals(tmp_path):
    e, *_ = _mk(tmp_path, momentum_strike="ATM", momentum_max_hold_sec=40, tick_dir=str(tmp_path / "d" / "ticks"))
    ces, _ = _chain(e)
    top = _run_burst(e, ces[24000.0], opt_start=110)
    sym = ces[24000.0]
    await _tick_and_fill(e, sym)
    assert e.pos is not None
    # NIFTY gives back 6 pts from its best -> fade exit
    e.feed.clock.t += timedelta(seconds=5)
    e._on_tick(Tick(e.s.index_symbol, top - 6, 0, e.now()), 0)
    e._last_sl_check = 1e18
    task = asyncio.create_task(feed_ticks(e, sym, [e.hub.last_tick[sym].ltp] * 20))
    await e._monitor(e.now())
    await task
    t = e.store.trades()[-1]
    assert e.pos is None and t.exit_reason == "fade" and t.strategy == "MOMO"
    import json as _j
    rows = [_j.loads(x) for x in (tmp_path / "d" / "momentum_journal.jsonl").read_text().splitlines()]
    assert rows[-1]["exit_reason"] == "fade" and "mfe_pts" in rows[-1] and rows[-1]["momentum"]["score"] >= 70


@pytest.mark.asyncio
async def test_opposite_momentum_exits_trade(tmp_path):
    e, *_ = _mk(tmp_path, momentum_strike="ATM", momentum_fade_points=100)
    ces, pes = _chain(e)
    top = _run_burst(e, ces[24000.0], opt_start=110)
    await _tick_and_fill(e, ces[24000.0])
    assert e.pos is not None
    e.momo.rearm_sec = 0
    for i in range(1, 31):                                    # a sharp fall right after
        e.feed.clock.t = T0 + timedelta(seconds=29 + i)
        p = top - (0.2 * i if i < 20 else 4 + 1.5 * (i - 19))
        e._on_tick(Tick(e.s.index_symbol, round(p, 2), 0, e.now()), 0)
    e._last_sl_check = 1e18
    task = asyncio.create_task(feed_ticks(e, ces[24000.0], [e.hub.last_tick[ces[24000.0]].ltp] * 20))
    await e._momentum_tick(e.now())
    await task
    assert e.pos is None and e.store.trades()[-1].exit_reason == "reverse"


@pytest.mark.asyncio
async def test_engine_skips_burst_when_auto_off(tmp_path):
    e, *_ = _mk(tmp_path)
    e.running = False
    ces, _ = _chain(e)
    _run_burst(e, ces[24000.0])
    await e._momentum_tick(e.now())
    assert e.pos is None and e.state()["momentum"]["recent"][0]["action"] == "skipped: auto-trading is off"


@pytest.mark.asyncio
async def test_momentum_only_disables_candle_strategies(tmp_path):
    e, *_ = _mk(tmp_path)
    await e._scan(e.now())
    assert "momentum-only" in e.note


def test_prev_extremes_from_closed_bars(tmp_path):
    e, *_ = _mk(tmp_path)
    e.hub.bars[e.s.index_symbol] = [dict(ts=T0 - timedelta(minutes=15 - i), open=23995, high=24005, low=23990,
                                         close=24000, volume=0) for i in range(15)]
    assert e._prev_extremes(T0) == (24005, 23990)


# ------------------------------------------------------------------ restart keeps today's risk state

@pytest.mark.asyncio
async def test_risk_counters_survive_restart(tmp_path):
    from app.engine import Engine
    from app.broker.paper import PaperBroker
    from app.models import TradeRecord
    e, f, b = make(tmp_path)
    now = e.now()
    for i, net in enumerate([-500.0, 300.0, -700.0]):
        e.store.add_trade(TradeRecord("X", "MOMO" if i < 2 else "SCALP", "CE", 65, now, 100, now + timedelta(seconds=30 + i),
                                      95, "stop", -325, 60, net, 94, 108, "paper"))
    await e.emergency_stop()
    e2 = Engine(e.s, e.store, f, PaperBroker(cash=1e6, slippage=0.0, seed=1))
    e2._restore_risk()
    st = e2.risk.st
    assert st.completed_trades == 2 and st.manual_trades == 1 and round(st.realized_net) == -900
    assert st.halted_reason == "emergency stop"
    ok, why = e2.risk.can_enter(now)
    assert not ok and "halted" in why


def test_restored_cooldown_uses_local_time(tmp_path):
    from app.models import TradeRecord
    e, f, b = make(tmp_path)
    now = e.now()
    e.store.add_trade(TradeRecord("X", "MOMO", "CE", 65, now, 100, now + timedelta(seconds=30), 95, "stop",
                                  -325, 60, -385, 94, 108, "paper"))
    e._restore_risk()                                   # the DB returns naive times – must not crash
    assert e.risk.can_enter(now + timedelta(minutes=30))[0]
    assert not e.risk.can_enter(now + timedelta(minutes=5))[0]
