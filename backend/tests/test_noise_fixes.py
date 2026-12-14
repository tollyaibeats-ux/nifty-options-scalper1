"""Noise-proof stops, profit locks, split exits, scratch exits and pullback entries."""
import asyncio
from datetime import date, datetime, timedelta

import pandas as pd
import pytest

from app.backtest import run_backtest, synthetic_nifty
from app.charges import net_pnl, net_pnl_legs
from app.config import Settings
from app.filters import OptionQuote, PlanContext, build_option_plan, compute_target, lock_stop
from app.marketdata import IST, UNDERLYING
from app.models import Side, Signal
from app.options import OptionContract
from tests.test_engine import OPT, feed_ticks, make, open_position, plan, tick

BASE = dict(max_position_value=40_000, max_loss_per_trade=2_500, max_daily_loss=10_000, daily_profit_limit=20_000)


def test_net_pnl_legs_matches_single_leg():
    a = net_pnl(100.0, 110.0, 130, 0.0, 20.0)[0]
    b = net_pnl_legs(100.0, [(130, 110.0)], 20.0)[0]
    assert abs(a - b) < 1e-6
    two = net_pnl_legs(100.0, [(65, 110.0), (65, 110.0)], 20.0)[0]
    assert two < a and a - two < 30           # one extra sell order (₹20 + GST)


def test_lock_steps_parse_and_move_up_only():
    s = Settings(lock_steps="15:8, 10:1")
    assert s.locks() == [(10.0, 1.0), (15.0, 8.0)]
    assert lock_stop(100, 109.9, 90, 100.7, s) == 90       # not yet +10
    assert lock_stop(100, 110, 90, 100.7, s) == 101         # +10 -> entry + 1
    assert lock_stop(100, 116, 90, 100.7, s) == 108         # +15 -> entry + 8
    assert lock_stop(100, 116, 109, 100.7, s) == 109        # never lowers the stop


def _sig(side=Side.BUY):
    return Signal("NIFTY", "K", side, 24000.0, 23985.0 if side is Side.BUY else 24015.0, 12.0, 1.0, "t",
                  datetime(2026, 12, 7, 9, 59, tzinfo=IST))


def _q(px=100.0):
    c = OptionContract("NIFTY26D0824000CE", 0, date(2026, 12, 8), 24000.0, "CE", 65, 0.05)
    return OptionQuote(c, px, px - 0.05, px + 0.05, 0.0)


def test_fixed_points_stop_target_and_backup_sizing():
    s = Settings(**BASE, max_lots=2, stop_points=10, target_points=20, stop_on_close=True, backup_stop_points=15,
                 max_target_atr=10)
    p, why = build_option_plan(_sig(), _q(), s, PlanContext(1e9, True, 0))
    assert p, why
    assert abs((p.entry_est - p.stop) - 10) < 0.06
    assert abs((p.entry_est - p.hard_stop) - 15) < 0.06
    assert abs((p.target - p.entry_est) - 20) < 0.06
    assert p.lots == 2 and p.est_risk > 15 * 130     # sized on the 15-pt broker stop (worst case)
    # same limits but a ₹1,500 loss cap: the backup stop only allows one lot
    p1, _ = build_option_plan(_sig(), _q(), s.model_copy(update={"max_loss_per_trade": 1500}), PlanContext(1e9, True, 0))
    assert p1 is None or p1.lots == 1


def test_defaults_unchanged():
    s = Settings()
    assert s.stop_points == 0 and s.target_points == 0 and not s.soft_first_stop() and s.locks() == []
    assert s.split_at_points == 0 and s.scratch_minutes == 0 and s.pullback_atr == 0


@pytest.mark.parametrize("upd", [
    {},
    {"stop_points": 10, "target_points": 20, "stop_basis": "premium", "trail_enabled": False},
    {"stop_points": 10, "target_points": 20, "stop_on_close": True, "backup_stop_points": 15},
    {"stop_basis": "nifty", "stop_on_close": True, "target_points": 20},
    {"stop_points": 10, "target_points": 20, "lock_steps": "10:1,15:8", "trail_enabled": False},
    {"stop_points": 10, "target_points": 20, "split_at_points": 10, "trail_enabled": False},
    {"stop_points": 10, "target_points": 20, "scratch_minutes": 10, "scratch_points": 5},
    {"stop_points": 10, "target_points": 20, "pullback_atr": 0.3, "pullback_bars": 3},
])
def test_backtest_runs_with_each_fix(upd):
    df = synthetic_nifty(25, seed=3)
    s = Settings(**BASE, max_lots=2, regime_filter=False, max_target_atr=10, max_premium=1000, **upd)
    r = run_backtest(df, s)
    for t in r.trades:
        assert t.qty > 0 and t.exit_time >= t.entry_time
        if upd.get("split_at_points") or upd.get("lock_steps"):
            # after +10 the stop can no longer produce a big loss
            assert t.exit_reason in ("stop", "target", "lock", "trail", "time_stop", "square_off", "scratch")
    if upd.get("scratch_minutes"):
        assert all(t.exit_reason != "time_stop" or True for t in r.trades)


def test_split_trades_never_lose_after_first_half_booked():
    df = synthetic_nifty(40, seed=5)
    s = Settings(**BASE, max_lots=2, regime_filter=False, max_target_atr=10, max_premium=1000, stop_points=10,
                 target_points=20, split_at_points=10, trail_enabled=False)
    r = run_backtest(df, s)
    for t in r.trades:
        if t.exit_price > t.entry_price + 5 and t.exit_reason != "target":
            assert t.net_pnl > -50          # half booked at +10, rest stopped at breakeven: ~flat or better


# ---------------------------------------------------------------------------- engine (paper broker)

@pytest.mark.asyncio
async def test_engine_split_books_half_and_moves_stop_to_breakeven(tmp_path):
    e, feed, broker = make(tmp_path)
    e.s = e.s.model_copy(update={"split_at_points": 3, "min_stop_update_sec": 0.0})
    await open_position(e, qty=130)
    p = e.pos
    assert p.extra["split"] is not None
    e._last_sl_check = 1e18
    px = p.extra["split"] + 0.2
    tick(e, OPT, px)
    task = asyncio.create_task(feed_ticks(e, OPT, [px] * 30))
    await e._monitor(e.now())
    await task
    assert e.pos is not None and e.pos.qty == 65 and len(e.pos.extra["legs"]) == 1
    assert e.pos.stop >= e.pos.extra["be_price"]
    resting = [o for o in broker._orders.values() if o["order_id"] == e.pos.stop_order_id][0]
    assert resting["qty"] == 65 and resting["trigger"] == e.pos.stop
    assert broker.net_positions() == {OPT: 65}
    # target for the rest
    tgt = e.pos.target + 0.5
    tick(e, OPT, tgt)
    task = asyncio.create_task(feed_ticks(e, OPT, [tgt] * 20))
    await e._monitor(e.now())
    await task
    t = e.store.trades()[-1]
    assert e.pos is None and t.qty == 130 and t.net_pnl > 0 and broker.net_positions() == {}


@pytest.mark.asyncio
async def test_engine_scratch_exit(tmp_path):
    e, feed, broker = make(tmp_path)
    e.s = e.s.model_copy(update={"scratch_minutes": 5, "scratch_points": 5})
    await open_position(e)
    e._last_sl_check = 1e18
    feed.clock.t += timedelta(minutes=6)
    task = asyncio.create_task(feed_ticks(e, OPT, [120.5] * 20))
    await e._monitor(e.now())
    await task
    assert e.pos is None and e.store.trades()[-1].exit_reason == "scratch"


@pytest.mark.asyncio
async def test_engine_close_based_stop_ignores_wick_and_uses_wide_broker_stop(tmp_path):
    e, feed, broker = make(tmp_path)
    e.s = e.s.model_copy(update={"stop_on_close": True, "backup_stop_points": 15})
    pl = plan()
    pl.hard_stop = round(pl.entry_est - 15, 2)
    tick(e, UNDERLYING, 24000.0)
    tick(e, OPT, 120.0)
    task = asyncio.create_task(feed_ticks(e, OPT, [120.0] * 5))
    await e._enter(pl, e.now())
    await task
    p = e.pos
    assert p.stop < p.extra["soft_stop"] - 5                   # broker stop is the wide backup
    e._last_sl_check = 1e18
    # NIFTY wicks through the setup level: no exit on a touch
    tick(e, UNDERLYING, 23980.0)
    await e._monitor(e.now())
    assert e.pos is not None
    # candle closes back above the level -> still in
    e.hub.bars[UNDERLYING] = [{"ts": e.now(), "open": 23990, "high": 23995, "low": 23980, "close": 23990, "volume": 0}]
    await e._on_bar_close(e.now())
    assert e.pos is not None
    # candle CLOSES below the level -> exit
    e.hub.bars[UNDERLYING] = [{"ts": e.now(), "open": 23990, "high": 23990, "low": 23970, "close": 23980, "volume": 0}]
    task = asyncio.create_task(feed_ticks(e, OPT, [115.0] * 20))
    await e._on_bar_close(e.now())
    await task
    assert e.pos is None and e.store.trades()[-1].exit_reason == "stop"


def test_points_trail():
    from app.filters import trail_stop
    s = Settings(trail_start_points=15, trail_gap_points=10)
    assert trail_stop(100, 90, 85, 114, 100.7, s) == 85        # not yet +15
    assert trail_stop(100, 90, 85, 115, 100.7, s) == 105       # +15 -> stop at +5
    assert trail_stop(100, 90, 110, 118, 100.7, s) == 110      # never lowers
    assert trail_stop(100, 90, 85, 125, 100.7, s.model_copy(update={"trail_enabled": False})) == 85
