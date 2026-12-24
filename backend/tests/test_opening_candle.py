import datetime as dt

from app.opening_candle import fetch, summarise

IST = dt.timezone(dt.timedelta(hours=5, minutes=30))


def day(d, o, h, l, c, last_close):
    t = dt.datetime.combine(d, dt.time(9, 15), IST)
    return [dict(date=t, open=o, high=h, low=l, close=c),
            dict(date=t + dt.timedelta(minutes=5), open=c, high=c + 5, low=c - 5, close=c + 1),
            dict(date=dt.datetime.combine(d, dt.time(15, 25), IST), open=last_close, high=last_close,
                 low=last_close, close=last_close)]


def test_first_candle_range_move_gap():
    rows = day(dt.date(2026, 12, 22), 25600, 25640, 25590, 25630, 25650) + \
           day(dt.date(2026, 12, 23), 25700, 25705, 25660, 25670, 25700)
    s = summarise(rows, 30)
    assert s["count"] == 2 and s["up"] == 1 and s["down"] == 1
    latest = s["days"][0]
    assert latest["date"] == "2026-12-23" and latest["range"] == 45 and latest["move"] == -30 and latest["gap"] == 50
    assert s["days"][1]["gap"] is None and s["avg_range"] == 47.5


def test_keeps_last_n_days_and_fetch_uses_5minute():
    rows = []
    for i in range(40):
        rows += day(dt.date(2026, 11, 1) + dt.timedelta(days=i), 25000, 25020, 24990, 25010, 25000)

    class K:
        def ltp(self, keys):
            return {"NSE:NIFTY 50": {"instrument_token": 256265, "last_price": 25000}}
        def historical_data(self, tok, frm, to, interval):
            assert tok == 256265 and interval == "5minute"
            return rows
    s = fetch(K(), 30)
    assert s["count"] == 30 and s["days"][-1]["date"] == "2026-11-11"


def test_break_and_follow_through():
    d = dt.date(2026, 12, 22)
    t = lambda h, m: dt.datetime.combine(d, dt.time(h, m), IST)
    rows = [dict(date=t(9, 15), open=100, high=110, low=95, close=108),      # green first candle
            dict(date=t(9, 20), open=108, high=109, low=96, close=100),      # inside
            dict(date=t(9, 25), open=100, high=125, low=99, close=124),      # breaks high first
            dict(date=t(10, 10), open=124, high=140, low=120, close=135),
            dict(date=t(15, 25), open=135, high=136, low=90, close=92)]      # day ends below first close
    s = summarise(rows, 30)
    x = s["days"][0]
    assert x["break"] == "high" and x["break_time"] == "09:25" and x["hour_up"] == 30 and not x["both_broken"]
    assert x["to_1015"] == 27 and x["day_move"] == -16
    assert s["break_with_colour_pct"] == 100 and s["hour_same_dir_pct"] == 100 and s["day_same_dir_pct"] == 0
    assert s["avg_follow_points"] == 30
