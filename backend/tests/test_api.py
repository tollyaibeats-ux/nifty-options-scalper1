import importlib
import os

import pytest
from fastapi.testclient import TestClient

from app.security import hash_password


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("DASHBOARD_PASSWORD_HASH", hash_password("pw123456"))
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path}/api.db")
    monkeypatch.setenv("TICK_DIR", f"{tmp_path}/data/ticks")      # keep test files out of ./data
    monkeypatch.setenv("COOKIE_SECURE", "false")
    monkeypatch.setenv("MAX_POSITION_VALUE", "50000")
    monkeypatch.setenv("MAX_LOSS_PER_TRADE", "150")
    monkeypatch.setenv("MAX_DAILY_LOSS", "400")
    monkeypatch.setenv("DAILY_PROFIT_LIMIT", "300")
    import app.main as m
    importlib.reload(m)
    with TestClient(m.app) as c:
        yield c


H = {"x-requested-with": "scalper"}


def test_auth_required(client):
    assert client.get("/api/state").status_code == 401
    assert client.post("/api/auth/login", json={"password": "nope"}).status_code == 401


def test_login_state_controls(client):
    assert client.post("/api/auth/login", json={"password": "pw123456"}).status_code == 200
    st = client.get("/api/state").json()
    assert st["mode"] == "paper" and st["simulated_data"] is True
    assert st["limits"]["max_trades"] == 3
    # POST without the anti-CSRF header is refused
    assert client.post("/api/control/start").status_code == 403
    assert client.post("/api/control/start", headers=H).json()["ok"]
    assert client.get("/api/state").json()["running"] is True
    assert client.post("/api/control/pause", headers=H).json()["ok"]
    assert client.get("/api/state").json()["risk"]["paused"] is True


def test_live_mode_blocked_without_readiness(client):
    client.post("/api/auth/login", json={"password": "pw123456"})
    r = client.post("/api/mode", json={"mode": "live", "password": "pw123456",
                                       "confirm": "I UNDERSTAND REAL MONEY IS AT RISK"}, headers=H)
    assert r.status_code == 412
    probs = r.json()["detail"]["problems"]
    assert any("LIVE_TRADING_ALLOWED" in p for p in probs)
    assert any("Kite" in p for p in probs)


def test_websocket_requires_auth(client):
    from starlette.websockets import WebSocketDisconnect
    with pytest.raises(WebSocketDisconnect):
        with client.websocket_connect("/ws") as ws:
            ws.receive_text()


def test_simple_pin_and_session_survives_restart(tmp_path, monkeypatch):
    monkeypatch.delenv("DASHBOARD_PASSWORD_HASH", raising=False)
    monkeypatch.setenv("DASHBOARD_PASSWORD", "2468")
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path}/pin.db")
    monkeypatch.setenv("COOKIE_SECURE", "false")
    import app.main as m
    importlib.reload(m)
    with TestClient(m.app) as c:
        assert c.post("/api/auth/login", json={"password": "1111"}).status_code == 401
        r = c.post("/api/auth/login", json={"password": "2468"})
        assert r.status_code == 200
        assert "max-age=2592000" in r.headers["set-cookie"].lower()      # 30 days
        tok = c.cookies.get("scalper_session")
    importlib.reload(m)                                                   # simulate a server restart
    with TestClient(m.app) as c2:
        c2.cookies.set("scalper_session", tok)
        assert c2.get("/api/auth/me").json()["authenticated"] is True


def test_paper_account_reset_on_startup(tmp_path, monkeypatch):
    monkeypatch.setenv("DASHBOARD_PASSWORD_HASH", hash_password("pw123456"))
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path}/acc.db")
    monkeypatch.setenv("TICK_DIR", f"{tmp_path}/data/ticks")
    monkeypatch.setenv("COOKIE_SECURE", "false")
    monkeypatch.setenv("PAPER_CAPITAL", "50000")
    monkeypatch.setenv("PAPER_ACCOUNT_START", "2026-12-30")
    monkeypatch.setenv("PAPER_ACCOUNT_RESET", "challenge-1")
    arch = tmp_path / "data" / "paper_history" / "2026-12-20"
    arch.mkdir(parents=True)
    (arch / "trades.csv").write_text("x\n")
    import app.main as m
    importlib.reload(m)
    with TestClient(m.app) as c:
        c.post("/api/auth/login", json={"password": "pw123456"})
        st = c.get("/api/state").json()
        assert st["running"] is False
        acc = st["account"]
        assert acc["capital"] == 50000 and acc["balance"] == 50000 and acc["start"] == "2026-12-30"
        assert not arch.exists()
        assert m.A.engine.broker.available_cash() == 50000
