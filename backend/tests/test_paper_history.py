"""Day-wise archive of paper trades and the daily 05:50 roll-over."""
import json
from datetime import datetime, timedelta

from app.marketdata import IST
from app.models import TradeRecord
from app.paper_history import PaperHistory
from app.store import Store
from tests.test_api import H, client  # noqa: F401


def _t(day, net, mode="paper"):
    ts = datetime(2026, 12, day, 10, 0, tzinfo=IST)
    return TradeRecord("NIFTY26D1524000CE", "MOMO", "CE", 130, ts, 100, ts + timedelta(seconds=30), 108,
                       "target", 1040, 90, net, 94, 108, mode)


def _hist(tmp_path):
    store = Store(f"sqlite:///{tmp_path}/h.db")
    j = tmp_path / "momentum_journal.jsonl"
    return store, j, PaperHistory(store, tmp_path / "paper_history", j)


def test_roll_archives_earlier_days_only(tmp_path):
    store, j, h = _hist(tmp_path)
    for d, net in ((14, 500), (14, -200), (15, 300), (16, 100)):
        store.add_trade(_t(d, net))
    store.add_trade(_t(15, 999, mode="live"))
    j.write_text("".join(json.dumps({"exit_time": f"2026-12-{d}T10:00:30+05:30", "mode": "paper", "d": d}) + "\n"
                         for d in (14, 15, 16)))
    assert h.roll_if_due(datetime(2026, 12, 16, 5, 0, tzinfo=IST)) == []          # before 05:50: nothing
    days = h.roll_if_due(datetime(2026, 12, 16, 5, 55, tzinfo=IST))
    assert days == ["2026-12-14", "2026-12-15"]
    left = store.trades(limit=100)
    assert {(t.exit_time.day, t.mode) for t in left} == {(16, "paper"), (15, "live")}   # live never touched
    assert [json.loads(x)["d"] for x in j.read_text().splitlines()] == [16]
    summary = {d["day"]: d for d in h.days()}
    assert summary["2026-12-14"]["trades"] == 2 and summary["2026-12-14"]["net"] == 300
    assert h.file("2026-12-15", "momentum_journal.jsonl") is not None
    assert h.file("../etc", "trades.csv") is None and h.file("2026-12-15", "passwd") is None


def test_archive_everything_and_append(tmp_path):
    store, j, h = _hist(tmp_path)
    store.add_trade(_t(14, 100))
    h.archive(before=None)
    store.add_trade(_t(14, 50))                       # a late one for the same day
    h.archive(before=None)
    assert store.trades(mode="paper") == []
    assert {d["day"]: d["trades"] for d in h.days()} == {"2026-12-14": 2}


def test_history_api(client):  # noqa: F811
    import app.main as m
    assert client.post("/api/auth/login", json={"password": "pw123456"}).status_code == 200
    m.A.store.add_trade(_t(14, 700))
    m.A.roll_history(everything=True)
    days = client.get("/api/paper/history").json()["days"]
    assert days[0]["day"] == "2026-12-14" and days[0]["net"] == 700
    r = client.get("/api/paper/history/2026-12-14/trades.csv")
    assert r.status_code == 200 and "net_pnl" in r.text
    assert client.get("/api/paper/history/2026-12-14/x.txt").status_code == 404
