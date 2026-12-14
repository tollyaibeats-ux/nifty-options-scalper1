from datetime import date, datetime, time, timedelta

import numpy as np
import pandas as pd
import pytest

from app.backtest import compute_metrics, run_backtest, synthetic_nifty, verdict, walk_forward
from app.charges import net_pnl, option_charges, target_price_for_net
from app.config import Settings
from app.filters import (OptionQuote, PlanContext, build_option_plan, event_block, expiry_block, regime_check)
from app.indicators import adx, build_features, opening_range, session_vwap
from app.models import Side, Signal
from app.options import (OptionChain, bs_delta, bs_price, option_type_for, pick_strike, weekly_expiry_for)
from app.risk import RiskManager

IST = "Asia/Kolkata"


def S(**kw):
    base = dict(max_position_value=30_000, max_loss_per_trade=1_500, max_daily_loss=3_000, daily_profit_limit=3_000,
                target_mode="per_share")   # most tests below use fixed ₹ targets; risk_multiple has its own tests
    base.update(kw)
    return Settings(**base)


# ---------------------------------------------------------------- charges (options, buy side)
def test_option_charges_components():
    ch = option_charges(100, 101, 65)
    assert ch.brokerage == 40
    assert ch.stt == pytest.approx(0.0015 * 101 * 65)           # sell side only
    assert ch.stamp == pytest.approx(0.00003 * 100 * 65)          # buy side only
    assert ch.gst == pytest.approx(0.18 * (ch.brokerage + ch.exchange + ch.sebi))
    assert 55 < ch.total < 70                                     # ≈ ₹60 per lot round trip


def test_brokerage_40_option():
    assert option_charges(100, 101, 65, brokerage_per_order=40).brokerage == 80


@pytest.mark.parametrize("mode,amt", [("per_share", 1.0), ("total_net", 1.0), ("per_share", 3.0)])
@pytest.mark.parametrize("qty", [65, 130])
def test_target_minimal_and_sufficient(mode, amt, qty):
    entry = 123.45
    tp = target_price_for_net(entry, qty, 65, mode, amt, 0.05)
    want = amt * qty if mode == "per_share" else amt
    assert net_pnl(entry, tp, qty, 0.05)[0] >= want
    assert net_pnl(entry, round(tp - 0.05, 2), qty, 0.05)[0] < want


# ---------------------------------------------------------------- options helpers
def test_option_type_and_strike():
    assert option_type_for(Side.BUY) == "CE" and option_type_for(Side.SELL) == "PE"
    assert pick_strike(24012, Side.BUY, 50, "ATM") == 24000
    assert pick_strike(24012, Side.BUY, 50, "ITM1") == 23950   # ITM call = lower strike
    assert pick_strike(24012, Side.SELL, 50, "ITM1") == 24050  # ITM put = higher strike


def test_weekly_expiry_tuesday_and_holiday():
    assert weekly_expiry_for(date(2026, 12, 7)) == date(2026, 12, 8)       # Mon -> Tue
    assert weekly_expiry_for(date(2026, 12, 8)) == date(2026, 12, 8)       # Tue is expiry day
    assert weekly_expiry_for(date(2026, 12, 9)) == date(2026, 12, 15)
    assert weekly_expiry_for(date(2026, 12, 7), holidays={date(2026, 12, 8)}) == date(2026, 12, 7)


def test_black_scholes_sanity():
    c = bs_price(24000, 24000, 7 / 365, 0.13, "CE")
    p = bs_price(24000, 24000, 7 / 365, 0.13, "PE")
    assert 100 < c < 250 and 80 < p < 250
    assert 0.45 < bs_delta(24000, 24000, 7 / 365, 0.13, "CE") < 0.6
    assert bs_price(24000, 24500, 1e-9, 0.13, "CE") == 0


def test_chain_lookup():
    rows = [dict(tradingsymbol=f"N{k}{t}", instrument_token=k, name="NIFTY", expiry=date(2026, 12, 8), strike=float(k),
                 instrument_type=t, lot_size=65) for k in range(23800, 24250, 50) for t in ("CE", "PE")]
    rows.append(dict(tradingsymbol="NFUT", instrument_token=1, name="NIFTY", expiry=date(2026, 12, 29), strike=0,
                     instrument_type="FUT", lot_size=65))
    ch = OptionChain(rows)
    assert ch.nearest_expiry(date(2026, 12, 7)) == date(2026, 12, 8)
    assert ch.contract(date(2026, 12, 8), 24000.0, "PE").tradingsymbol == "N24000PE"
    assert ch.near_future(date(2026, 12, 7))["tradingsymbol"] == "NFUT"
    assert len(ch.around(date(2026, 12, 8), 24010, 50, 2)) == 10


# ---------------------------------------------------------------- indicators
def test_no_lookahead_in_features():
    df = synthetic_nifty(3, seed=2)
    full = build_features(df)
    cut = 500
    part = build_features(df.iloc[:cut])
    cols = ["ema9", "ema21", "rsi", "atr", "vwap", "st_dir", "or_high", "os_high", "res", "sup", "h_trend", "h_adx",
            "rvol", "atr_exp", "vwap_x", "gap_pct"]
    pd.testing.assert_frame_equal(full.iloc[:cut][cols], part[cols], check_exact=False, rtol=1e-9)


def test_index_without_volume_uses_twap_and_ignores_rvol():
    df = synthetic_nifty(2)
    df["volume"] = 0
    f = build_features(df)
    assert f["vwap"].notna().all() and np.isinf(f["rvol"]).all()


def test_adx_high_in_trend_low_in_chop():
    idx = pd.date_range("2026-01-05 09:15", periods=300, freq="5min", tz=IST)
    trend = pd.DataFrame({"close": np.linspace(100, 160, 300)}, index=idx)
    chop = pd.DataFrame({"close": 100 + np.sin(np.arange(300)) * 0.5}, index=idx)
    for d in (trend, chop):
        d["open"], d["high"], d["low"] = d.close.shift().fillna(d.close), d.close + 0.3, d.close - 0.3
    assert adx(trend).iloc[-1] > 40 and adx(chop).iloc[-1] < 20


def test_opening_settle_range():
    df = synthetic_nifty(1)
    h, l = opening_range(df, 2)
    assert h.iloc[:2].isna().all() and h.iloc[2:].notna().all()


# ---------------------------------------------------------------- regime / events / expiry
class R:  # minimal row stub
    def __init__(self, **kw):
        self.__dict__.update(dict(close=24000.0, atr=10.0, h_adx=30.0, atr_exp=1.2, vwap_x=1, h_trend=1,
                                  vwap=23990.0, rng_high=float("nan"), rng_low=float("nan"),
                                  rng_top_touches=float("nan"), rng_bot_touches=float("nan")))
        self.__dict__.update(kw)


RANGE_ROW = dict(h_adx=12.0, h_trend=0, rng_high=24050.0, rng_low=23990.0, rng_top_touches=3.0, rng_bot_touches=2.0,
                 close=24010.0)


def test_classify_regime():
    from app.filters import classify_regime
    s = S()
    assert classify_regime(R(), s)[0] == "UP"
    assert classify_regime(R(h_trend=-1, close=23980.0), s)[0] == "DOWN"
    assert classify_regime(R(**RANGE_ROW), s)[0] == "RANGE"
    assert classify_regime(R(h_adx=12.0), s)[0] == "DEAD"                       # no trend, no range
    assert classify_regime(R(atr=200.0), s)[0] == "CHAOS"
    assert classify_regime(R(**{**RANGE_ROW, "rng_bot_touches": 1.0}), s)[0] == "DEAD"   # one touch is not a range
    assert classify_regime(R(**{**RANGE_ROW, "rng_high": 24020.0}), s)[0] == "DEAD"      # too narrow to pay costs
    assert classify_regime(R(vwap_x=9), s)[0] == "DEAD"                          # choppy


def test_strategy_routing_by_regime():
    from app.filters import strategy_allowed
    s = S()
    assert strategy_allowed("C", Side.BUY, "UP", s) == ""
    assert strategy_allowed("C", Side.SELL, "UP", s)              # no counter-trend trend trades
    assert strategy_allowed("C", Side.SELL, "DOWN", s) == ""
    assert strategy_allowed("H", Side.BUY, "RANGE", s) == ""
    assert strategy_allowed("H", Side.BUY, "UP", s)
    assert strategy_allowed("G", Side.BUY, "DEAD", s) == ""       # squeeze breakout comes out of quiet markets
    assert strategy_allowed("B", Side.SELL, "CHAOS", s)
    assert strategy_allowed("H", Side.BUY, "UP", S(regime_filter=False)) == ""


# ---------------------------------------------------------------- new strategies F–J (hand-built bars)
from types import SimpleNamespace as NS

BASE = dict(open=24000.0, high=24005.0, low=23995.0, close=24000.0, volume=1000, atr=10.0, vwap=24000.0,
            ema9=24000.0, ema21=24000.0, rsi=50.0, rvol=1.0, pdh=float("nan"), pdl=float("nan"),
            broke_pdh=0.0, broke_pdl=0.0, sq_recent=0.0, hh10=24010.0, ll10=23990.0, rng_high=float("nan"),
            rng_low=float("nan"), rng_top_touches=float("nan"), rng_bot_touches=float("nan"))


def bars(*specs):
    out = []
    for k, sp in enumerate(specs):
        out.append(NS(Index=pd.Timestamp("2026-12-07 11:00", tz=IST) + pd.Timedelta(minutes=k), **{**BASE, **sp}))
    return out


def test_strategy_f_pdh_retest_long():
    from app.strategies import strategy_f_pdh_pdl_retest as F
    lvl = dict(pdh=24000.0, broke_pdh=1.0, vwap=23990.0, ema9=24005.0, ema21=23995.0)
    rows = bars(*[dict(lvl, close=24010.0, high=24015.0, low=24005.0)] * 30,
                dict(lvl, open=24006.0, close=24004.0, high=24008.0, low=24001.0),   # retest of PDH
                dict(lvl, open=24003.0, close=24002.0, high=24006.0, low=24000.5),
                dict(lvl, open=24002.0, close=24004.0, high=24007.0, low=24001.0),
                dict(lvl, open=24004.0, close=24014.0, high=24015.0, low=24003.0))   # confirmation
    sig = F(rows, len(rows) - 1, "NIFTY", {})
    assert sig and sig.side is Side.BUY and sig.stop < 24000.0


def test_strategy_g_squeeze_breakout_down():
    from app.strategies import strategy_g_squeeze as G
    rows = bars(*[dict()] * 30, dict(sq_recent=1.0, rvol=2.0, open=23996.0, high=23997.0, low=23978.0, close=23980.0))
    sig = G(rows, len(rows) - 1, "NIFTY", {})
    assert sig and sig.side is Side.SELL and sig.stop > 23980.0


def test_strategy_h_range_bounce_long_has_room():
    from app.strategies import strategy_h_range_bounce as H
    rng = dict(rng_high=24060.0, rng_low=24000.0, rng_top_touches=2.0, rng_bot_touches=3.0, rsi=40.0)
    rows = bars(dict(rng), dict(rng, open=24008.0, high=24009.0, low=24001.0, close=24003.0),
                dict(rng, open=24003.0, high=24012.0, low=24002.0, close=24011.0))
    sig = H(rows, 2, "NIFTY", {})
    assert sig and sig.side is Side.BUY and sig.room == pytest.approx(49.0) and sig.stop < 24000.0
    rows[2].rng_top_touches = 1.0
    assert H(rows, 2, "NIFTY", {}) is None   # one touch at the top is not a range


def test_strategy_i_failed_breakout_short():
    from app.strategies import strategy_i_failed_breakout as I
    rng = dict(rng_high=24060.0, rng_low=24000.0, rng_top_touches=2.0, rng_bot_touches=2.0)
    rows = bars(dict(rng, close=24050.0), dict(rng, close=24063.0, high=24068.0, low=24055.0),
                dict(rng, close=24064.0, high=24066.0, low=24058.0), dict(rng, open=24062.0, close=24064.0, high=24065.0, low=24058.0),
                dict(rng, open=24063.0, high=24064.0, low=24050.0, close=24052.0))     # back inside, bearish
    sig = I(rows, 4, "NIFTY", {})
    assert sig and sig.side is Side.SELL and sig.stop > 24068.0 and sig.room == pytest.approx(52.0)


def test_strategy_j_needs_live_oi():
    from app.strategies import strategy_j_oi_levels as J
    rows = bars(dict(), dict(open=24006.0, high=24008.0, low=23999.0, close=24002.0),
                dict(open=24002.0, high=24012.0, low=24001.0, close=24011.0))
    assert J(rows, 2, "NIFTY", {}) is None                       # backtests have no OI -> never fires
    sig = J(rows, 2, "NIFTY", {"oi_support": 24000.0, "oi_resistance": 24200.0, "basis": 0.0})
    assert sig and sig.side is Side.BUY and sig.room == pytest.approx(189.0)


def test_planner_rejects_target_beyond_range():
    sig = _sig()
    sig.room = 6.0   # only 6 index points to the other side of the range
    plan, why = build_option_plan(sig, _q(), S(target_amount=6, min_reward_risk=0.1), _ctx())
    assert plan is None and any("beyond range" in w for w in why)


def test_event_and_expiry_blocks():
    ev = [{"date": "2026-12-05", "start": "09:15", "end": "11:00", "name": "RBI policy"}]
    assert "RBI" in event_block(datetime(2026, 12, 5, 10, 0), ev)
    assert event_block(datetime(2026, 12, 5, 11, 30), ev) == ""
    tue = date(2026, 12, 8)
    assert "skip" in expiry_block(datetime(2026, 12, 8, 10), tue, S(expiry_day_mode="skip"))
    assert expiry_block(datetime(2026, 12, 8, 12), tue, S(expiry_day_mode="until")) == ""
    assert expiry_block(datetime(2026, 12, 8, 13, 30), tue, S(expiry_day_mode="until"))
    assert expiry_block(datetime(2026, 12, 7, 13, 30), tue, S(expiry_day_mode="skip")) == ""


# ---------------------------------------------------------------- planner
def _sig(side=Side.BUY, ref=24000.0, stop=23985.0, atr=12.0):
    return Signal("NIFTY", "C", side, ref, stop, atr, 1.0, "t", datetime(2026, 12, 7, 10, 0))


def _q(ltp=120.0, spread=0.10, typ="CE"):
    from app.options import OptionContract
    c = OptionContract("NIFTY26D0824000" + typ, 1, date(2026, 12, 8), 24000.0, typ, 65)
    return OptionQuote(c, ltp, ltp - spread / 2, ltp + spread / 2, 0.5)


def _ctx(**kw):
    d = dict(available_cash=1e6, broker_ok=True, underlying_data_age=0.5)
    d.update(kw)
    return PlanContext(**d)


def test_plan_whole_lots_and_limits():
    s = S(target_amount=6, min_reward_risk=0.5, max_lots=3)
    plan, why = build_option_plan(_sig(), _q(), s, _ctx())
    assert plan, why
    assert plan.qty % 65 == 0 and 1 <= plan.lots <= 3
    assert plan.est_risk <= s.max_loss_per_trade
    assert plan.qty * plan.entry_est <= s.max_position_value
    assert plan.stop < plan.entry_est < plan.target
    assert plan.opt_type == "CE"


def test_plan_rejects_and_explains():
    s = S()
    cases = [(_ctx(broker_ok=False), _q(), "broker"), (_ctx(underlying_data_age=30), _q(), "stale"),
             (_ctx(), _q(ltp=10), "premium out of range"), (_ctx(), _q(spread=5), "spread")]
    for ctx, q, word in cases:
        plan, why = build_option_plan(_sig(), q, s, ctx)
        assert plan is None and any(word in w for w in why), why


def test_one_rupee_target_fails_reward_risk():
    """₹1/unit net on a ~₹60/lot cost base vs a normal stop -> rejected by reward:risk."""
    plan, why = build_option_plan(_sig(), _q(), S(target_amount=1, min_reward_risk=1.0), _ctx())
    assert plan is None and any("reward:risk" in w for w in why)


def test_lot_too_expensive_for_limits():
    plan, why = build_option_plan(_sig(), _q(ltp=300), S(max_position_value=10_000), _ctx())
    assert plan is None and "max position" in why[0]


def test_unconfigured_limits_block():
    plan, why = build_option_plan(_sig(), _q(), Settings(), _ctx())
    assert plan is None and "risk limits not configured" in why


def test_live_readiness():
    assert Settings().live_readiness_problems()
    assert S(live_trading_allowed=True, data_source="kite").live_readiness_problems() == []


# ---------------------------------------------------------------- risk
def test_risk_max_three_trades_and_cooldown():
    rm = RiskManager(S(max_consecutive_losses=10, max_daily_loss=10_000, daily_profit_limit=10_000))
    t = datetime(2026, 1, 5, 10, 0)
    for _ in range(3):
        assert rm.can_enter(t)[0]
        rm.on_entry_filled()
        rm.on_trade_closed(t, 5.0, "NIFTY", "BUY", "target")
        assert not rm.can_enter(t + timedelta(minutes=1))[0]
        t += timedelta(minutes=10)
    ok, why = rm.can_enter(t)
    assert not ok and "limit" in why


def test_failed_order_is_not_a_trade():
    rm = RiskManager(S())
    rm.record_order_attempt(datetime(2026, 1, 5, 10))
    rm.on_entry_failed()
    assert rm.st.completed_trades == 0


def test_daily_loss_limit_halts_and_new_day_resets():
    rm = RiskManager(S(max_daily_loss=100))
    rm.on_entry_filled()
    rm.on_trade_closed(datetime(2026, 1, 5, 10), -120, "NIFTY", "BUY", "stop")
    assert rm.st.halted_reason == "daily loss limit reached"
    assert rm.can_enter(datetime(2026, 1, 6, 10))[0]


def test_no_same_direction_reentry_after_stop():
    rm = RiskManager(S(cooldown_minutes_after_loss=1))
    t = datetime(2026, 1, 5, 10, 0)
    rm.on_trade_closed(t, -10, "NIFTY", "BUY", "stop")
    assert not rm.can_enter(t + timedelta(minutes=5), "NIFTY", "BUY")[0]
    assert rm.can_enter(t + timedelta(minutes=5), "NIFTY", "SELL")[0]


# ---------------------------------------------------------------- backtest
def test_backtest_obeys_limits_and_buys_only():
    s = S(target_amount=8, min_reward_risk=0.5)
    r = run_backtest(synthetic_nifty(40, seed=3), s)
    assert r.trades, r.rejections
    by_day = {}
    for t in r.trades:
        by_day[t.entry_time.date()] = by_day.get(t.entry_time.date(), 0) + 1
        assert t.side in ("CE", "PE") and t.qty % 65 == 0
        assert t.exit_time.date() == t.entry_time.date() and t.exit_time.time() <= time(15, 30)
        assert (t.exit_time - t.entry_time) <= timedelta(minutes=s.max_hold_minutes + 1)
    assert all(v <= 3 for v in by_day.values())
    tr = sorted(r.trades, key=lambda t: t.entry_time)
    for a, b in zip(tr, tr[1:]):
        assert b.entry_time > a.exit_time


def _random_walk(days, seed):
    rng = np.random.default_rng(seed)
    frames, price = [], 24000.0
    for d in pd.bdate_range("2026-01-05", periods=days):
        idx = pd.date_range(pd.Timestamp(d).tz_localize(IST) + pd.Timedelta(hours=9, minutes=15), periods=375, freq="1min")
        c = price * np.exp(np.cumsum(rng.normal(0, 0.00042, 375)))
        o = np.concatenate([[price], c[:-1]])
        w = np.abs(rng.normal(0, 0.0002, 375)) * c
        frames.append(pd.DataFrame({"open": o, "high": np.maximum(o, c) + w, "low": np.minimum(o, c) - w, "close": c,
                                    "volume": rng.lognormal(9, 0.5, 375).astype(int)}, index=idx))
        price = c[-1]
    return pd.concat(frames).round(2)


def test_backtester_has_no_free_lunch_on_random_walk():
    """On a driftless random walk priced at fair IV, buying options after costs must lose.
    Guards against optimistic bias in the premium/execution model."""
    s = S(target_amount=8, min_reward_risk=0.5)
    total = 0.0
    for seed in (1, 2):
        df = _random_walk(40, seed)
        iv = np.log(df.close).diff().std() * np.sqrt(375 * 252)
        total += run_backtest(df, s, default_iv=iv).metrics().get("net_total", 0)
    assert total < 0


def test_verdict_requires_sample():
    ok, why = verdict({"trades": 10})
    assert not ok and "out-of-sample" in why[0]


def test_walk_forward_smoke():
    out = walk_forward(synthetic_nifty(30, seed=5), S(target_amount=8, min_reward_risk=0.5), "C", 15, 5)
    assert out["folds"] and "oos_metrics" in out


# ---------------------------------------------------------------- default target: multiple of risk
def test_default_target_is_risk_multiple():
    assert Settings().target_mode.value == "risk_multiple" and Settings().target_rr == 1.5


@pytest.mark.parametrize("rr", [1.0, 1.5, 2.0])
def test_risk_multiple_target_pays_rr_times_risk(rr):
    from app.filters import compute_target
    s = S(target_mode="risk_multiple", target_rr=rr)
    entry, stop, qty = 120.0, 110.0, 65
    tgt = compute_target(entry, stop, qty, 65, s)
    risk = -net_pnl(entry, stop - 0.1, qty)[0]
    reward = net_pnl(entry, tgt, qty, 0.05)[0]
    assert reward >= rr * risk
    assert net_pnl(entry, round(tgt - 0.05, 2), qty, 0.05)[0] < rr * risk   # smallest such price


def test_risk_multiple_plan_passes_reward_risk():
    s = S(target_mode="risk_multiple", target_rr=1.5, max_target_atr=10)
    plan, why = build_option_plan(_sig(), _q(), s, _ctx())
    assert plan, why
    assert plan.est_reward / plan.est_risk >= 1.5 - 1e-6
    assert breakeven_win_rate_of(plan) < 0.41     # 1.5R target -> breakeven win rate 40%


def breakeven_win_rate_of(plan):
    from app.filters import breakeven_win_rate
    return breakeven_win_rate(plan)


# ---------------------------------------------------------------- trailing stop rule
def test_trail_stop_rule():
    from app.filters import trail_stop
    s = S(trail_enabled=True, breakeven_at_r=1.0, trail_start_r=1.0, trail_gap_r=0.75)
    entry, init, be = 100.0, 90.0, 101.0           # R = 10
    assert trail_stop(entry, init, init, 105.0, be, s) == 90.0      # +0.5R: unchanged
    assert trail_stop(entry, init, init, 110.0, be, s) == 102.5     # +1R: max(BE 101, 110-7.5)
    assert trail_stop(entry, init, 102.5, 120.0, be, s) == 112.5    # +2R: 120-7.5
    assert trail_stop(entry, init, 112.5, 111.0, be, s) == 112.5    # never moves down
    assert trail_stop(entry, init, init, 150.0, be, S(trail_enabled=False)) == 90.0


def test_breakeven_price_covers_charges():
    from app.filters import breakeven_price
    s = S()
    be = breakeven_price(120.0, 65, s)
    assert net_pnl(120.0, be, 65, 0.05)[0] >= 0 > net_pnl(120.0, round(be - 0.05, 2), 65, 0.05)[0]


def test_backtest_trailing_exits_are_labelled():
    r = run_backtest(synthetic_nifty(40, seed=3), S(target_mode="risk_multiple", let_winners_run=True))
    reasons = {t.exit_reason for t in r.trades}
    assert "trail" in reasons
    for t in r.trades:
        if t.exit_reason == "trail":
            assert t.stop > 0


def test_min_stop_widens_noise_stops_and_shrinks_size():
    sig = _sig(stop=23998.0, atr=12.0)                 # 2-point stop, inside 1m noise
    s = S(target_amount=6, min_reward_risk=0.1, max_lots=3, min_stop_atr=1.0)
    plan, why = build_option_plan(sig, _q(), s, _ctx())
    assert plan, why
    assert plan.underlying_stop == pytest.approx(24000.0 - 12.0)   # widened to 1 ATR
    tight, _ = build_option_plan(sig, _q(), S(target_amount=6, min_reward_risk=0.1, max_lots=3, min_stop_atr=0.0), _ctx())
    assert tight.underlying_stop == 23998.0 and plan.entry_est - plan.stop > tight.entry_est - tight.stop


# ---------------------------------------------------------------- price action K / L
PA = dict(or_high=float("nan"), or_low=float("nan"), res=float("nan"), sup=float("nan"), vwap=23950.0)


def test_k_pin_bar_at_round_number_long():
    from app.strategies import strategy_k_level_rejection as K
    rows = bars(dict(PA), dict(PA, open=24012, high=24014, low=24006, close=24008),
                dict(PA, open=24009, high=24012, low=24000.5, close=24011))     # hammer tagging 24000
    sig = K(rows, 2, "NIFTY", {})
    assert sig and sig.side is Side.BUY and "24000" in sig.reason and sig.stop < 24000.5


def test_k_bearish_engulfing_at_vwap():
    from app.strategies import strategy_k_level_rejection as K
    rows = bars(dict(PA), dict(PA, vwap=24050.0, open=24040, high=24049, low=24039, close=24048),
                dict(PA, vwap=24050.0, open=24050, high=24051, low=24034, close=24036))
    sig = K(rows, 2, "NIFTY", {})
    assert sig and sig.side is Side.SELL and "VWAP" in sig.reason and sig.stop > 24051


def test_k_ignores_rejection_away_from_levels():
    from app.strategies import strategy_k_level_rejection as K
    rows = bars(dict(PA), dict(PA, open=24062, high=24064, low=24056, close=24058),
                dict(PA, open=24059, high=24062, low=24050.5, close=24061))     # hammer at 24050: no level
    assert K(rows, 2, "NIFTY", {}) is None


def test_l_inside_bar_breakout():
    from app.strategies import strategy_l_inside_bar as L
    rows = bars(dict(), dict(open=24000, high=24015, low=23995, close=24012),    # mother bar (20 pts)
                dict(open=24010, high=24012, low=24003, close=24006),            # inside bar
                dict(open=24008, high=24020, low=24007, close=24019))            # breaks mother high
    sig = L(rows, 3, "NIFTY", {})
    assert sig and sig.side is Side.BUY and sig.stop < 24003
    rows[2].high = 24016                                                         # not inside any more
    assert L(rows, 3, "NIFTY", {}) is None


def test_level_group_routing():
    from app.filters import strategy_allowed
    s = S()
    assert strategy_allowed("K", Side.BUY, "UP", s) == ""
    assert strategy_allowed("K", Side.SELL, "UP", s)              # no counter-trend rejection trades
    assert strategy_allowed("K", Side.SELL, "RANGE", s) == ""
    assert strategy_allowed("K", Side.BUY, "DEAD", s)
    assert strategy_allowed("L", Side.BUY, "RANGE", s)            # inside-bar breakouts need a trend


# ---------------------------------------------------------------- market hub: stale ticks after a restart
def test_stale_tick_after_seed_does_not_duplicate_bars():
    from zoneinfo import ZoneInfo
    from app.backtest import synthetic_day_bars
    from app.marketdata import MarketHub
    from app.models import Tick
    tz = ZoneInfo(IST)
    hub = MarketHub()
    hist = synthetic_day_bars(date(2026, 12, 11), 25700, seed=1, with_volume=True)
    last = hist.index[-1]
    hub.seed("X", hist)
    # first tick after start carries the previous (already seeded) minute's exchange time
    hub.update(Tick("X", 25710, 1000, last.to_pydatetime() + timedelta(seconds=30)))
    hub.update(Tick("X", 25712, 1100, last.to_pydatetime() + timedelta(minutes=1, seconds=5)))
    df = hub.frame("X")
    assert not df.index.has_duplicates and df.index.is_monotonic_increasing
    build_features(df)          # used to raise "cannot reindex on an axis with duplicate labels"


def test_to_frame_drops_duplicate_minutes():
    from app.marketdata import MarketHub
    t = pd.Timestamp("2026-12-14 09:41", tz=IST)
    bar = dict(open=1, high=1, low=1, close=1, volume=1)
    df = MarketHub.to_frame([dict(ts=t, **bar), dict(ts=t, **{**bar, "close": 2})])
    assert len(df) == 1 and df["close"].iloc[0] == 2


def test_late_tick_after_flush_merges_into_closed_bar():
    from zoneinfo import ZoneInfo
    from app.marketdata import MarketHub
    from app.models import Tick
    tz = ZoneInfo(IST)
    hub = MarketHub()
    t0 = datetime(2026, 12, 14, 10, 6, 10, tzinfo=tz)
    hub.update(Tick("X", 100.0, 0, t0), 5)
    hub.flush(datetime(2026, 12, 14, 10, 7, 0, 200000, tzinfo=tz))      # wall clock rolls first
    hub.update(Tick("X", 101.0, 0, t0.replace(second=59)), 3)              # late tick stamped 10:06:59
    hub.update(Tick("X", 102.0, 0, t0.replace(minute=7, second=2)), 1)
    hub.flush(datetime(2026, 12, 14, 10, 8, 0, tzinfo=tz))
    df = hub.frame("X")
    assert list(df.index.minute) == [6, 7]
    assert df["close"].iloc[0] == 101.0 and df["high"].iloc[0] == 101.0 and df["volume"].iloc[0] == 8


def test_index_change_uses_exchange_prev_close():
    from app.marketdata import MarketHub
    from app.models import Tick
    from zoneinfo import ZoneInfo
    hub = MarketHub()
    hub.update(Tick("NIFTY 50", 25700.0, 0, datetime(2026, 12, 14, 11, 0, tzinfo=ZoneInfo(IST)), prev_close=25681.0), 0)
    assert hub.prev_close["NIFTY 50"] == 25681.0
