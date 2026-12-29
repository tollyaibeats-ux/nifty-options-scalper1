"""MANUAL_HANDS_OFF: Quick Scalp trades get no stop order and no automatic exits of any kind."""
from datetime import timedelta

import pytest

import asyncio

from tests.test_engine import _with_pe_chain, feed_ticks, make, tick
from tests.test_scalp import _scalp


@pytest.mark.asyncio
async def test_scalp_hands_off_never_auto_exits(tmp_path):
    e, feed, broker = make(tmp_path)
    e.s = e.s.model_copy(update={"scalp_lots": 1, "scalp_target_points": 8, "scalp_stop_points": 6,
                                 "manual_hands_off": True, "max_loss_per_trade": 10})   # would normally refuse
    sym = _with_pe_chain(e)
    res = await _scalp(e, sym)
    assert res["ok"], res
    p = e.pos
    assert p.extra["hands_off"] and p.stop_order_id is None
    for px in (p.entry_price + 50, p.entry_price - 50):        # far past target, then far past stop
        e._last_sl_check = 1e18
        tick(e, sym, px)
        await e._monitor(e.now() + timedelta(hours=6))          # past time stop and square-off
        assert e.pos is p
    assert e.state()["position"]["hands_off"] is True
    tick(e, sym, p.entry_price + 5)
    task = asyncio.create_task(feed_ticks(e, sym, [p.entry_price + 5] * 20))
    await e.square_off_all("manual")                            # EXIT NOW still works
    await task
    assert e.pos is None and e.store.trades()[-1].exit_reason == "manual"
