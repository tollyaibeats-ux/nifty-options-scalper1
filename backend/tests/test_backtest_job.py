"""In-app backtest: Kite download (mocked), saved-data loading, and the API flow."""
import importlib
import time
from datetime import datetime, timedelta

import pandas as pd
import pytest
from fastapi.testclient import TestClient

import app.backtest_job as bj
from app.backtest import synthetic_nifty


class FakeKite:
    """Mimics the parts of KiteConnect the downloader uses."""

    def __init__(self, fut_ok=True):
        self.fut_ok = fut_ok
        self.calls = []
        self.df = synthetic_nifty(40, seed=9)

    def instruments(self, exch):
        if exch == "NSE":
            return [{"tradingsymbol": "NIFTY 50", "instrument_token": 1}, {"tradingsymbol": "INDIA VIX", "instrument_token": 2}]
        return [{"name": "NIFTY", "instrument_type": "FUT", "instrument_token": 3,
                 "expiry": datetime.now().date() + timedelta(days=20)}]

    def historical_data(self, token, frm, to, interval, continuous=False):
        self.calls.append((token, interval, continuous))
        assert interval == "minute" and (to - frm) <= timedelta(days=60)
        if token == 3 and not self.fut_ok:
            raise Exception("continuous minute data not available")
        d = self.df.copy()
        if token == 2:
            d[["open", "high", "low", "close"]] = 13.5
        d = d.tz_convert("Asia/Kolkata")
        lo, hi = pd.Timestamp(frm).tz_localize("Asia/Kolkata"), pd.Timestamp(to).tz_localize("Asia/Kolkata")
        d = d[(d.index >= d.index[0]) & (d.index <= d.index[-1])]   # fake: same rows for every chunk (deduped later)
        return [{"date": ts.to_pydatetime(), **r} for ts, r in zip(d.index, d.to_dict("records"))]


def test_download_history_writes_csvs_and_chunks(tmp_path, monkeypatch):
    monkeypatch.setattr(bj.time, "sleep", lambda s: None)
    k = FakeKite()
    info = bj.download_history(k, 130, tmp_path)
    assert info["index"] > 0 and info["vix"] > 0 and info["fut"] > 0
    assert sum(1 for c in k.calls if c[0] == 1) == 3            # 130 days -> 3 chunks of ≤59 days
    assert any(c[2] for c in k.calls if c[0] == 3)              # futures requested as continuous
    df, vix, src = bj.load_saved(365, tmp_path)
    assert "futures" in src and len(df) and len(vix)


def test_download_falls_back_to_index_without_futures(tmp_path, monkeypatch):
    monkeypatch.setattr(bj.time, "sleep", lambda s: None)
    info = bj.download_history(FakeKite(fut_ok=False), 40, tmp_path)
    assert info["fut"] == 0
    df, vix, src = bj.load_saved(365, tmp_path)
    assert "index" in src


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("DASHBOARD_PASSWORD", "2468")
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path}/a.db")
    monkeypatch.setenv("COOKIE_SECURE", "false")
    monkeypatch.setenv("BACKTEST_WORKERS", "2")
    monkeypatch.setattr(bj, "REPORT_PATH", tmp_path / "report.json")
    monkeypatch.setattr(bj, "TRADES_PATH", tmp_path / "trades.csv")
    monkeypatch.setattr(bj, "HISTORY_DIR", tmp_path / "history")
    import app.main as m
    importlib.reload(m)
    monkeypatch.setattr(m, "REPORT_PATH", tmp_path / "report.json")
    monkeypatch.setattr(m, "TRADES_PATH", tmp_path / "trades.csv")
    monkeypatch.setattr(m, "HISTORY_DIR", tmp_path / "history")
    with TestClient(m.app) as c:
        c.post("/api/auth/login", json={"password": "2468"})
        yield c


H = {"x-requested-with": "scalper"}


def _wait(c, timeout=240):
    end = time.time() + timeout
    while time.time() < end:
        st = c.get("/api/backtest/status").json()
        if st["status"] != "running":
            return st
        time.sleep(1)
    raise AssertionError("backtest did not finish")


def test_kite_source_requires_login(client):
    st = client.get("/api/backtest/status").json()
    assert st["kite_ready"] is False and st["has_saved_data"] is False
    assert client.post("/api/backtest/run", json={"source": "kite", "days": 90}, headers=H).json()["ok"]
    st = _wait(client)
    assert st["status"] == "error" and "Log in to Kite" in st["error"]


def test_simulated_backtest_end_to_end(client):
    assert client.get("/api/backtest/latest").json() == {"available": False}
    r = client.post("/api/backtest/run", json={"source": "simulated", "days": 60, "target_rr": 1.5,
                                               "strategies": ["C", "E", "H"]}, headers=H)
    assert r.status_code == 200
    assert client.post("/api/backtest/run", json={"source": "simulated", "days": 60}, headers=H).status_code == 409
    st = _wait(client)
    assert st["status"] == "done", st
    rep = client.get("/api/backtest/latest").json()
    assert rep["available"] and rep["synthetic"] and set(rep["strategies"]) == {"C", "E", "H"}
    assert "metrics" in rep["combined"] and "equity" in rep["combined"]
    for v in rep["strategies"].values():
        assert "oos_metrics" in v["walk_forward"] and "equity_oos" in v
    csv = client.get("/api/backtest/trades.csv")
    assert csv.status_code == 200 and csv.text.startswith("entry_time,")


def test_backtest_validation(client):
    assert client.post("/api/backtest/run", json={"source": "x"}, headers=H).status_code == 400
    assert client.post("/api/backtest/run", json={"source": "simulated", "days": 5}, headers=H).status_code == 400
    assert client.post("/api/backtest/run", json={"source": "simulated", "strategies": ["J"]}, headers=H).json()["ok"]
    st = _wait(client)
    assert st["status"] == "error" and "cannot be backtested" in st["error"]


@pytest.mark.asyncio
async def test_compare_run_writes_side_by_side_report(tmp_path, monkeypatch):
    import app.backtest_job as bj
    from app.config import Settings
    monkeypatch.setattr(bj, "REPORT_PATH", tmp_path / "r.json")
    monkeypatch.setattr(bj, "TRADES_PATH", tmp_path / "t.csv")
    s = Settings(max_position_value=36000, max_loss_per_trade=1500, max_daily_loss=3000, daily_profit_limit=6000,
                 regime_filter=False)
    job = bj.BacktestJob(s)
    job.start({"source": "simulated", "days": 60, "compare": True, "lots": 2, "strategies": ["K", "L", "C"]},
              lambda: None)
    await job.task
    assert job.state["status"] == "done", job.state
    import json
    rep = json.loads((tmp_path / "r.json").read_text())
    assert rep["mode"] == "compare" and [r["key"] for r in rep["compare"]][0] == "now"
    assert {r["key"] for r in rep["compare"]} == {k for k, _, _ in bj.VARIANTS}
    assert rep["settings"]["lots"] == 2 and rep["settings"]["trades_per_day"] == 1
    for r in rep["compare"]:
        assert "per_month" in r and "trades_list" not in r
    assert (tmp_path / "t.csv").read_text().startswith("variant,")


def test_compare_settings_trades_per_day():
    from app.backtest_job import compare_settings
    from app.config import Settings
    s = Settings(max_position_value=36000, max_loss_per_trade=1500, max_daily_loss=3000, daily_profit_limit=6000)
    assert compare_settings(s).max_trades_per_day == 1
    assert compare_settings(s, 2, 3).max_trades_per_day == 3
    assert compare_settings(s, 2, 9).max_trades_per_day == 3
