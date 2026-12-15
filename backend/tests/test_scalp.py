"""Quick Scalp: one-tap ATM entries with fixed points target/stop and their own daily count."""
import asyncio

import pytest

from app.marketdata import UNDERLYING
from tests.test_engine import _with_pe_chain, feed_ticks, make, tick


async def _scalp(e, sym, px=150.0, **kw):
    tick(e, UNDERLYING, 24100.0)
    tick(e, sym, px)
    task = asyncio.create_task(feed_ticks(e, sym, [px] * 5))
    res = await e.quick_scalp("PE", **kw)
    await task
    return res


async def _close_at(e, sym, px, sl_check=False):
    e._last_sl_check = 0 if sl_check else 1e18
    tick(e, sym, px)
    task = asyncio.create_task(feed_ticks(e, sym, [px] * 20))
    await e._monitor(e.now())
    await task


@pytest.mark.asyncio
async def test_scalp_buys_atm_with_points_target_and_stop(tmp_path):
    e, feed, broker = make(tmp_path)
    e.s = e.s.model_copy(update={"scalp_lots": 1, "scalp_target_points": 8, "scalp_stop_points": 6})
    e.pause()                                     # pause stops the automation, not one-tap trades
    sym = _with_pe_chain(e)                       # 24100 PE = ATM for NIFTY 24100
    res = await _scalp(e, sym)
    assert res["ok"], res
    p = e.pos
    assert p.symbol == sym and p.strategy == "SCALP" and p.qty == 65
    assert abs(p.target - p.entry_price - 8) < 0.06 and abs(p.entry_price - p.stop - 6) < 0.06
    assert p.stop_order_id                       # resting broker stop at −6
    await _close_at(e, sym, p.target + 0.5)
    t = e.store.trades()[-1]
    assert e.pos is None and t.exit_reason == "target" and t.net_pnl > 0
    snap = e.risk.snapshot()
    assert snap["manual_trades"] == 1 and snap["completed_trades"] == 0


@pytest.mark.asyncio
async def test_scalp_has_own_daily_limit_and_ignores_auto_limit(tmp_path):
    e, feed, broker = make(tmp_path)
    e.s = e.s.model_copy(update={"scalp_lots": 1, "max_trades_per_day": 1, "max_manual_trades_per_day": 2,
                                 "min_seconds_between_orders": 0, "daily_profit_limit": 1e9})
    e.risk.s = e.s
    e.risk.st.completed_trades = 1                 # the automation already used its 1 trade today
    sym = _with_pe_chain(e)
    for _ in range(2):
        feed.clock.t += __import__("datetime").timedelta(seconds=20)
        res = await _scalp(e, sym)
        assert res["ok"], res
        await _close_at(e, sym, e.pos.target + 0.5)
    feed.clock.t += __import__("datetime").timedelta(seconds=20)
    res = await _scalp(e, sym)
    assert not res["ok"] and "manual trade limit" in res["error"]


@pytest.mark.asyncio
async def test_scalp_losses_count_toward_daily_loss_limit(tmp_path):
    e, feed, broker = make(tmp_path)
    e.s = e.s.model_copy(update={"scalp_lots": 2, "max_lots": 2, "scalp_stop_points": 10, "max_daily_loss": 1000,
                                 "max_loss_per_trade": 2000, "min_seconds_between_orders": 0,
                                 "max_position_value": 1e6})
    e.risk.s = e.s
    sym = _with_pe_chain(e)
    res = await _scalp(e, sym)
    assert res["ok"], res
    await _close_at(e, sym, e.pos.stop - 0.1, sl_check=True)          # stop hit
    assert e.pos is None
    assert e.risk.st.halted_reason == "daily loss limit reached"
    res = await _scalp(e, sym)
    assert not res["ok"] and "halted" in res["error"]


@pytest.mark.asyncio
async def test_scalp_rejects_bad_input(tmp_path):
    e, feed, broker = make(tmp_path)
    tick(e, UNDERLYING, 24100.0)
    assert not (await e.quick_scalp("XX"))["ok"]
