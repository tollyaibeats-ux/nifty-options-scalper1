import datetime as dt

from app.opening_backtest import run

IST = dt.timezone(dt.timedelta(hours=5, minutes=30))


def mk(d, path):
    """path: list of (open, high, low, close) from 09:15 onward, one per minute."""
    t0 = dt.datetime.combine(d, dt.time(9, 15), IST)
    return [dict(date=t0 + dt.timedelta(minutes=i), open=o, high=h, low=l, close=c) for i, (o, h, l, c) in enumerate(path)]


def test_red_buys_pe_and_hits_target():
    rows = mk(dt.date(2026, 12, 22), [(100, 101, 90, 92), (92, 93, 85, 86), (86, 87, 80, 81)] + [(81, 82, 80, 81)] * 9)
    r = run(rows, 5, 5)
    t = r["days"][0]
    assert t["buy"] == "PE" and t["exit"] == "target" and t["opt_pts"] == 5 and t["rupees"] == 5 * 195 - 115


def test_stop_first_when_both_in_same_minute_and_timeout():
    rows = mk(dt.date(2026, 12, 22), [(100, 110, 99, 108), (108, 120, 97, 110)] + [(110, 111, 109, 110)] * 9)
    assert run(rows, 5, 5)["days"][0]["exit"] == "stop"
    flat = mk(dt.date(2026, 12, 23), [(100, 110, 99, 108)] + [(108, 110, 106, 109)] * 10)
    t = run(flat, 5, 5)["days"][0]
    assert t["exit"] == "time" and t["exit_min"] == "09:24" and t["opt_pts"] == 0.5
