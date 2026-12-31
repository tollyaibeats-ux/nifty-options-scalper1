import datetime as dt

from app.breakout_backtest import run

IST = dt.timezone(dt.timedelta(hours=5, minutes=30))


def test_breakout_backtest_finds_the_move_and_scores_it():
    d = dt.date(2026, 12, 30)
    t0 = dt.datetime.combine(d, dt.time(9, 15), IST)
    rows = [dict(date=t0 + dt.timedelta(minutes=i), open=25500, high=25510, low=25490, close=25500, volume=1000)
            for i in range(20)]                                            # quiet 09:15–09:34
    rows.append(dict(date=t0 + dt.timedelta(minutes=20), open=25505, high=25530, low=25504, close=25528, volume=2500))
    rows.append(dict(date=t0 + dt.timedelta(minutes=21), open=25528, high=25560, low=25526, close=25555, volume=2000))
    rows.append(dict(date=t0 + dt.timedelta(minutes=22), open=25555, high=25556, low=25540, close=25545, volume=1500))
    r = run(rows)
    assert r["alerts"] == 1 and r["targets"] == 1
    t = r["trades"][0]
    assert t["side"] == "CE" and t["time"] == "09:35" and t["opt_pts"] == 14 and t["rupees"] == 14 * 195 - 115
