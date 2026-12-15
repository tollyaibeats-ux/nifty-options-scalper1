"""Engine order lifecycle for BUYING options, against the paper broker with a manual clock/feed."""
import asyncio
import json
from datetime import date, datetime, timedelta

import pytest

from app.broker.base import BrokerError
from app.broker.paper import PaperBroker
from app.config import Settings
from app.engine import Engine
from app.marketdata import IST, UNDERLYING
from app.models import Side, Signal, Tick, TradePlan
from app.store import Store

OPT = "NIFTY26D0824000CE"


class ManualClock:
    def __init__(self):
        self.t = datetime(2026, 12, 7, 10, 0, tzinfo=IST)

    def now(self):
        return self.t


class ManualFeed:
    is_simulated = True
    connected = True
    chain = None

    def __init__(self):
        self.clock = ManualClock()
        self.subs = set()

    def seed_history(self, hub):
        pass

    def ensure_options(self, syms):
        self.subs |= set(syms)

    async def run(self, on_tick):
        await asyncio.sleep(3600)


def make(tmp_path, **broker_kw):
    s = Settings(max_position_value=30_000, max_loss_per_trade=1_500, max_daily_loss=3_000, daily_profit_limit=3_000,
                 entry_fill_timeout_sec=1, max_hold_minutes=15)
    e = Engine(s, Store(f"sqlite:///{tmp_path}/t.db"), ManualFeed(), PaperBroker(cash=1e6, slippage=0.0, seed=1, **broker_kw))
    e.running = True
    return e, e.feed, e.broker


def tick(e, sym, px):
    e._on_tick(Tick(sym, px, 0, e.now(), bid=round(px - 0.05, 2), ask=round(px + 0.05, 2)), 100)


def plan(qty=65, direction=Side.BUY):
    sig = Signal("NIFTY", "C", direction, 24000.0, 23985.0 if direction is Side.BUY else 24015.0, 12.0, 1.0, "t",
                 datetime(2026, 12, 7, 9, 59, tzinfo=IST))
    return TradePlan(sig, qty, 120.05, 112.05, 125.0, 60, 600, 300, symbol=OPT, lots=qty // 65, lot_size=65,
                     underlying_stop=sig.stop, opt_type="CE" if direction is Side.BUY else "PE", strike=24000.0,
                     expiry=date(2026, 12, 8))


async def feed_ticks(e, sym, prices, delay=0.05):
    for p in prices:
        tick(e, sym, p)
        await asyncio.sleep(delay)


async def open_position(e, qty=65):
    tick(e, UNDERLYING, 24000.0)
    tick(e, OPT, 120.0)
    task = asyncio.create_task(feed_ticks(e, OPT, [120.0] * 5))
    await e._enter(plan(qty), e.now())
    await task


@pytest.mark.asyncio
async def test_buy_then_sell_at_target(tmp_path):
    e, feed, broker = make(tmp_path)
    await open_position(e)
    assert e.phase == "OPEN" and e.pos.qty == 65 and e.pos.stop_order_id
    orders = broker.orders()
    assert [o for o in orders if o.tag.endswith("SL")][0].status == "TRIGGER PENDING"
    tgt = e.pos.target
    tick(e, OPT, tgt + 0.5)
    task = asyncio.create_task(feed_ticks(e, OPT, [tgt + 0.5] * 20))
    await e._monitor(e.now())
    await task
    assert e.pos is None and e.phase == "IDLE"
    t = e.store.trades()[0]
    assert t.exit_reason == "target" and t.side == "CE" and t.net_pnl >= 65 * 1.0 - 1e-6
    assert broker.net_positions() == {}
    assert e.risk.st.completed_trades == 1


@pytest.mark.asyncio
async def test_never_sells_more_than_held(tmp_path):
    e, feed, broker = make(tmp_path)
    with pytest.raises(BrokerError):
        broker.place_order(symbol=OPT, side="SELL", qty=65, order_type="LIMIT", price=100)


@pytest.mark.asyncio
async def test_rejected_entry_not_counted(tmp_path):
    e, feed, broker = make(tmp_path, reject_prob=1.0)
    tick(e, UNDERLYING, 24000.0)
    tick(e, OPT, 120.0)
    await e._enter(plan(), e.now())
    assert e.pos is None and e.risk.st.completed_trades == 0 and e.risk.st.order_attempts == 1


@pytest.mark.asyncio
async def test_unfilled_entry_cancelled(tmp_path):
    e, feed, broker = make(tmp_path)
    tick(e, UNDERLYING, 24000.0)
    tick(e, OPT, 120.0)
    await e._enter(plan(), e.now())   # no further ticks -> never fills
    assert e.pos is None and all(o.status == "CANCELLED" for o in broker.orders())


@pytest.mark.asyncio
async def test_premium_stop_at_broker(tmp_path):
    e, feed, broker = make(tmp_path)
    await open_position(e)
    stop = e.pos.stop
    tick(e, OPT, stop - 0.1)    # trigger SL; limit is stop - 6 ticks so it fills
    e._last_sl_check = 0
    await e._monitor(e.now())
    assert e.pos is None and e.store.trades()[-1].exit_reason == "stop"
    assert ("NIFTY", "BUY") in e.risk.st.stopped_out


@pytest.mark.asyncio
async def test_underlying_invalidation_exits(tmp_path):
    e, feed, broker = make(tmp_path)
    await open_position(e)
    tick(e, UNDERLYING, 23980.0)  # below the NIFTY invalidation level 23985
    e._last_sl_check = 1e18
    task = asyncio.create_task(feed_ticks(e, OPT, [118.0] * 30))
    await e._monitor(e.now())
    await task
    assert e.pos is None and e.store.trades()[-1].exit_reason == "stop"


@pytest.mark.asyncio
async def test_time_stop(tmp_path):
    e, feed, broker = make(tmp_path)
    await open_position(e)
    feed.clock.t += timedelta(minutes=16)
    e._last_sl_check = 1e18
    task = asyncio.create_task(feed_ticks(e, OPT, [120.5] * 30))
    await e._monitor(e.now())
    await task
    assert e.pos is None and e.store.trades()[-1].exit_reason == "time_stop"


@pytest.mark.asyncio
async def test_square_off_time(tmp_path):
    e, feed, broker = make(tmp_path)
    await open_position(e)
    feed.clock.t = feed.clock.t.replace(hour=15, minute=10)
    e._last_sl_check = 1e18
    task = asyncio.create_task(feed_ticks(e, OPT, [120.2] * 30))
    await e._monitor(e.now())
    await task
    assert e.pos is None and e.store.trades()[-1].exit_reason == "square_off"


@pytest.mark.asyncio
async def test_no_order_if_underlying_already_through_stop(tmp_path):
    e, feed, broker = make(tmp_path)
    tick(e, UNDERLYING, 23980.0)
    tick(e, OPT, 120.0)
    await e._enter(plan(), e.now())
    assert broker.orders() == [] and e.risk.st.order_attempts == 0


@pytest.mark.asyncio
async def test_duplicate_intent_suppressed(tmp_path):
    e, feed, broker = make(tmp_path, reject_prob=1.0)
    tick(e, UNDERLYING, 24000.0)
    tick(e, OPT, 120.0)
    await e._enter(plan(), e.now())
    n = len(broker.orders())
    e.risk.st.last_order_attempt = None
    await e._enter(plan(), e.now())
    assert len(broker.orders()) == n


@pytest.mark.asyncio
async def test_partial_fill_uses_filled_qty(tmp_path):
    e, feed, broker = make(tmp_path, partial_fill_prob=1.0)
    tick(e, UNDERLYING, 24000.0)
    tick(e, OPT, 120.0)

    async def one():
        await asyncio.sleep(0.1)
        tick(e, OPT, 120.0)
    task = asyncio.create_task(one())
    await e._enter(plan(qty=130), e.now())
    await task
    assert e.pos is not None and e.pos.qty == 65
    assert [o for o in broker.orders() if o.tag.endswith("SL")][0].pending_qty == 65


@pytest.mark.asyncio
async def test_emergency_stop_flattens(tmp_path):
    e, feed, broker = make(tmp_path)
    await open_position(e)
    task = asyncio.create_task(feed_ticks(e, OPT, [121.0] * 40))
    res = await e.emergency_stop()
    await task
    assert res["ok"] and e.pos is None and not e.running
    assert not e.risk.can_enter(e.now() + timedelta(hours=1))[0]


@pytest.mark.asyncio
async def test_state_serialisable(tmp_path):
    e, feed, broker = make(tmp_path)
    await open_position(e)
    json.dumps(e.state(), default=str)


@pytest.mark.asyncio
async def test_trailing_stop_moves_broker_stop_and_exits_in_profit(tmp_path):
    e, feed, broker = make(tmp_path)
    e.s = e.s.model_copy(update={"min_stop_update_sec": 0.0, "let_winners_run": True})
    await open_position(e)
    p = e.pos
    r = p.entry_price - p.extra["initial_stop"]
    sl_id = p.stop_order_id
    e._last_sl_check = 1e18
    # premium rallies 2R: stop must move to at least breakeven, then trail
    for px in (p.entry_price + 1.2 * r, p.entry_price + 2.0 * r):
        tick(e, OPT, px)
        await e._monitor(e.now())
    assert p.stop >= p.extra["be_price"] and p.stop > p.extra["initial_stop"]
    resting = [o for o in broker._orders.values() if o["order_id"] == sl_id][0]
    assert resting["trigger"] == p.stop                       # the BROKER stop moved, not just the app's copy
    assert e.state()["position"]["stop_state"] == "trailing"
    # premium falls back through the trailed stop -> broker SL fills -> exit reason 'trail', still a profit
    tick(e, OPT, p.stop - 0.1)
    e._last_sl_check = 0
    await e._monitor(e.now())
    t = e.store.trades()[-1]
    assert e.pos is None and t.exit_reason == "trail" and t.net_pnl > 0
    assert ("NIFTY", "BUY") not in e.risk.st.stopped_out       # a profitable trail is not a stop-out


@pytest.mark.asyncio
async def test_order_update_push_wakes_waiter_fast(tmp_path):
    e, feed, broker = make(tmp_path)
    broker.listeners.append(e.on_order_update)
    tick(e, UNDERLYING, 24000.0)
    tick(e, OPT, 120.0)
    oid = broker.place_order(symbol=OPT, side="BUY", qty=65, order_type="LIMIT", price=121.0, tag="x")

    async def fill_soon():
        await asyncio.sleep(0.05)
        broker.on_tick(OPT, 120.0)
    loop = asyncio.get_running_loop()
    t0 = loop.time()
    task = asyncio.create_task(fill_soon())
    upd = await e._wait_final(oid, 5)
    await task
    assert upd.status == "COMPLETE" and loop.time() - t0 < 0.3   # no 0.5 s polling delay


def test_paper_modify_rules():
    b = PaperBroker(cash=1e6, slippage=0.0)
    b.on_tick(OPT, 100.0)
    buy = b.place_order(symbol=OPT, side="BUY", qty=65, order_type="LIMIT", price=101)
    b.on_tick(OPT, 100.0)
    sl = b.place_order(symbol=OPT, side="SELL", qty=65, order_type="SL", trigger_price=90, price=89)
    b.modify_order(sl, trigger_price=95, price=94)
    b.on_tick(OPT, 94.5)                       # triggers at the NEW stop
    with pytest.raises(BrokerError):
        b.modify_order(sl, trigger_price=96)   # cannot move a triggered / filled stop


@pytest.mark.asyncio
async def test_tick_recorder_writes_daily_gzip(tmp_path):
    import pandas as pd
    from app.tick_recorder import TickRecorder
    rec = TickRecorder(str(tmp_path / "ticks"))
    t0 = datetime(2026, 12, 7, 9, 15, 1, tzinfo=IST)
    for k in range(5):
        rec.add(Tick(OPT, 120.0 + k, 1000 + k, t0 + timedelta(seconds=k), 119.95, 120.05, 5000))
    await rec.flush()
    rec.add(Tick(UNDERLYING, 24000.0, 7, t0 + timedelta(seconds=9)))
    await rec.flush()                                  # second append to the same day file
    df = pd.read_csv(tmp_path / "ticks" / "2026-12-07.csv.gz")
    assert len(df) == 6 and list(df.columns) == ["ts", "symbol", "ltp", "bid", "ask", "volume", "oi"]
    assert df["ltp"].iloc[4] == 124.0


def test_recorder_off_for_simulated_feed(tmp_path):
    e, feed, broker = make(tmp_path)
    assert e.recorder is None


class _Chain:
    def __init__(self, contracts):
        self.c = contracts

    def contract(self, expiry, strike, typ):
        return next((o for o in self.c if o.expiry == expiry and o.strike == strike and o.opt_type == typ), None)

    def nearest_expiry(self, d):
        return min(o.expiry for o in self.c if o.expiry >= d)

    def around(self, expiry, spot, step, width):
        return [o for o in self.c if o.expiry == expiry]


def _with_pe_chain(e):
    from app.options import OptionContract
    pe = OptionContract("NIFTY26D0824100PE", 7, date(2026, 12, 8), 24100.0, "PE", 65)
    e.feed.chain = _Chain([pe])
    return pe.tradingsymbol


@pytest.mark.asyncio
async def test_manual_entry_buys_chosen_contract_with_stop(tmp_path):
    e, feed, broker = make(tmp_path)
    e.running = False                          # manual entry works with auto-trading off
    sym = _with_pe_chain(e)
    tick(e, UNDERLYING, 24000.0)
    tick(e, sym, 150.0)
    task = asyncio.create_task(feed_ticks(e, sym, [150.0] * 5))
    res = await e.manual_entry(24100, "pe", lots=1, stop_points=10)
    await task
    assert res["ok"], res
    assert e.pos.symbol == sym and e.pos.qty == 65 and e.pos.strategy == "MANUAL"
    assert e.pos.stop_order_id                 # protective SL placed at the broker
    assert e.state()["position"]["underlying_stop"] is None
    await e._monitor(e.now())                  # NIFTY placeholder level must never trigger an exit
    assert e.pos is not None


@pytest.mark.asyncio
async def test_manual_entry_respects_risk_limits(tmp_path):
    e, feed, broker = make(tmp_path)
    sym = _with_pe_chain(e)
    tick(e, UNDERLYING, 24000.0)
    tick(e, sym, 150.0)
    res = await e.manual_entry(24100, "PE", lots=1, stop_points=40)     # 40 × 65 > ₹1,500 max loss
    assert not res["ok"] and "max loss" in res["error"]
    res = await e.manual_entry(23000, "PE", lots=1, stop_points=10)
    assert not res["ok"] and "not found" in res["error"]
    e.risk.halt("emergency stop")             # 'pause' only stops the automation; a halt blocks everything
    res = await e.manual_entry(24100, "PE", lots=1, stop_points=10)
    assert not res["ok"] and "halted" in res["error"]
    assert e.pos is None
