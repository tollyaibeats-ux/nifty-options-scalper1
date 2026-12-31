"""Breakout alerts: all four conditions, the anti-chop filters, strike choice and the 2-minute follow-up."""
import datetime as dt

from app.breakout import BreakoutScanner

IST = dt.timezone(dt.timedelta(hours=5, minutes=30))
D = dt.date(2026, 12, 31)


def at(h, m, s=0):
    return dt.datetime.combine(D, dt.time(h, m, s), IST)


def bar(t, o, h, l, c, v):
    return dict(ts=t, open=o, high=h, low=l, close=c, volume=v)


def quiet_morning(n=20, px=25500.0):
    """09:15 onwards: tight 20-pt range, steady volume."""
    return [bar(at(9, 15) + dt.timedelta(minutes=i), px, px + 10, px - 10, px, 1000) for i in range(n)]


def test_ce_alert_when_all_four_hold():
    sc = BreakoutScanner()
    closed = quiet_morning()                                     # 09:15 … 09:34
    now = at(9, 35, 40)
    live = bar(at(9, 35), 25505, 25530, 25504, 25528, 2500)      # green, top of range, 2.5× volume
    a = sc.evaluate(now, closed, live, 25528, spot=25480.0)
    assert a is not None and a.side == "CE" and a.strike == 25450      # ATM 25500 − 50
    assert a.text == "BUY NIFTY 25450 CE | Spot: 25480.00 | Vol: 2.5x | SL: -8 pts | Target: +14 pts | Max Hold: 2 mins"
    # 180 s lock
    assert sc.evaluate(now + dt.timedelta(seconds=60), closed, live, 25528, 25480.0) is None
    assert sc.checks["cooldown"]


def test_each_filter_blocks():
    closed = quiet_morning()
    live = bar(at(9, 35), 25505, 25530, 25504, 25528, 2500)
    # low volume
    assert BreakoutScanner().evaluate(at(9, 35, 40), closed, {**live, "volume": 1500}, 25528, 25480.0) is None
    # long upper wick: price back in the middle of the candle
    assert BreakoutScanner().evaluate(at(9, 35, 40), closed, {**live, "high": 25560}, 25528, 25480.0) is None
    # outside the time window (11:30)
    late = [{**b, "ts": b["ts"]} for b in closed]
    assert BreakoutScanner().evaluate(at(11, 30), late, live, 25528, 25480.0) is None
    # not compressed: 5-candle range 60 pts
    wide = closed[:-5] + [bar(b["ts"], 25500, 25540, 25480, 25500, 1000) for b in closed[-5:]]
    sc = BreakoutScanner()
    assert sc.evaluate(at(9, 35, 40), wide, {**live, "high": 25545, "close": 25544}, 25544, 25480.0) is None
    assert sc.checks["compressed"] is False


def test_pe_alert_and_daily_cap_and_follow_up():
    sc = BreakoutScanner()
    closed = quiet_morning()
    live = bar(at(9, 35), 25495, 25496, 25470, 25472, 2500)      # red, bottom of range
    a = sc.evaluate(at(9, 35, 40), closed, live, 25472, spot=25440.0)
    assert a.side == "PE" and a.strike == 25500                  # ATM 25450 + 50
    a.symbol = "NIFTY26JAN25500PE"
    sc.follow(at(9, 35, 41), {a.symbol: 120.0}, 25472)
    done = sc.follow(at(9, 36, 0), {a.symbol: 134.5}, 25450)
    assert done and a.result == "target" and a.result_pts == 14
    # cap: 5 a day
    sc2 = BreakoutScanner()
    t = at(9, 35, 40)
    for i in range(7):
        sc2.evaluate(t + dt.timedelta(seconds=200 * i), closed, live, 25472, 25440.0)
    assert len(sc2.alerts) == 5


def test_follow_up_estimates_from_futures_without_option_ticks():
    sc = BreakoutScanner()
    closed = quiet_morning()
    live = bar(at(9, 35), 25505, 25530, 25504, 25528, 2500)
    a = sc.evaluate(at(9, 35, 40), closed, live, 25528, 25480.0)
    sc.follow(at(9, 36, 0), {}, 25528 - 14)                     # futures −14 → option ≈ −8.4
    assert a.result == "stop" and a.est


def test_test_alert_is_not_counted_or_followed():
    sc = BreakoutScanner()
    t = sc.test_alert(at(9, 30), "PE", 25440.0, 25460.0)
    assert t.test and t.strike == 25500 and t.text.startswith("TEST · BUY NIFTY 25500 PE")
    closed = quiet_morning()
    live = bar(at(9, 35), 25505, 25530, 25504, 25528, 2500)
    a = sc.evaluate(at(9, 35, 40), closed, live, 25528, 25480.0)    # test did not start the 3-minute lock
    assert a is not None and sc.checks["alerts_today"] == 0
    assert sc.follow(at(9, 40), {}, 25528) and t.result == "test"
