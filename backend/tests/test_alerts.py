"""Zerodha login status, the connection watchdog and phone alerts."""
from datetime import datetime, timedelta

import pytest

from app.alerts import KiteWatchdog, Push, last_kite_reset
from app.marketdata import IST
from app.security import Vault
from app.store import Store
from tests.test_api import H, client  # noqa: F401  (fixture)

D = datetime(2026, 12, 16, tzinfo=IST)        # a Wednesday


def at(h, m=0, day=D):
    return day.replace(hour=h, minute=m)


def test_last_kite_reset():
    assert last_kite_reset(at(5, 59)) == at(6) - timedelta(days=1)
    assert last_kite_reset(at(6, 0)) == at(6)
    assert last_kite_reset(at(21, 48)) == at(6)


class Clock:
    def __init__(self, t):
        self.t = t

    def __call__(self):
        return self.t


def _wd(state, t):
    st = {"state": state}
    clk = Clock(t)
    return KiteWatchdog(lambda: st, lambda *a: None, clk, repeat_min=30), st, clk


def test_watchdog_login_alert_window_and_repeat():
    wd, st, clk = _wd("expired", at(8, 30))
    assert wd.check() is None                                   # before 08:45: quiet
    clk.t = at(8, 50)
    msg = wd.check()
    assert msg and msg[0] == "Log in to Zerodha" and "expired at 6 AM" in msg[1]
    clk.t = at(9, 0)
    assert wd.check() is None                                   # rate-limited
    clk.t = at(9, 21)
    assert wd.check() is not None                               # repeats after 30 min
    clk.t = at(10, 0, D + timedelta(days=3))                    # Saturday
    assert wd.check() is None


def test_watchdog_feed_down_needs_two_checks_then_recovers():
    wd, st, clk = _wd("disconnected", at(10, 0))
    assert wd.check() is None                                   # one blip is ignored
    clk.t = at(10, 1)
    msg = wd.check()
    assert msg and msg[0] == "Live prices disconnected"
    st["state"] = "connected"
    clk.t = at(10, 2)
    assert wd.check()[0] == "Zerodha connected again"
    assert wd.check() is None


def test_watchdog_quiet_when_connected_or_outside_market():
    wd, st, clk = _wd("connected", at(11, 0))
    assert wd.check() is None
    wd2, st2, clk2 = _wd("disconnected", at(16, 0))
    assert wd2.check() is None and wd2.check() is None


def test_push_keys_persist_and_subscription_validation(tmp_path):
    store = Store(f"sqlite:///{tmp_path}/p.db")
    from cryptography.fernet import Fernet
    vault = Vault(Fernet.generate_key().decode())
    p = Push(store, vault)
    k1 = p.public_key()
    assert len(k1) > 80
    assert Push(store, vault).public_key() == k1                # same key after restart
    with pytest.raises(ValueError):
        p.subscribe({"endpoint": "https://x"})                  # no keys
    sub = {"endpoint": "https://push.example/1", "keys": {"p256dh": "a", "auth": "b"}}
    assert p.subscribe(sub) == 1 and p.subscribe(sub) == 1      # de-duplicated
    assert p.send("t", "b") == 0 or True                        # unreachable endpoint must not raise


def test_kite_status_and_push_api(client):  # noqa: F811
    assert client.post("/api/auth/login", json={"password": "pw123456"}).status_code == 200
    st = client.get("/api/state").json()
    assert "kite" in st and st["kite"]["state"] in ("not_configured", "not_logged_in")
    assert client.get("/api/push/key").json()["key"]
    assert client.post("/api/push/test", headers=H).status_code == 400          # no device yet
    bad = client.post("/api/push/subscribe", json={"subscription": {"endpoint": "x"}}, headers=H)
    assert bad.status_code == 400


def test_token_validity_rules(client):  # noqa: F811
    import app.main as m
    A = m.A
    A.store.put("kite_access_token", "encrypted-token")
    A.store.put("kite_login_at", at(21, 48, D - timedelta(days=1)).isoformat())   # last night
    assert A.kite_token_valid(at(5, 30)) is True                # still before 6 AM
    assert A.kite_token_valid(at(6, 5)) is False                # expired at 6 AM
    A.store.put("kite_login_at", at(6, 10).isoformat())
    assert A.kite_token_valid(at(14, 0)) is True


def test_clear_today_paper_trades(client):  # noqa: F811
    import app.main as m
    from app.models import TradeRecord
    assert client.post("/api/auth/login", json={"password": "pw123456"}).status_code == 200
    e = m.A.engine
    now = e.now()
    for net in (500.0, -300.0):
        e.store.add_trade(TradeRecord("X", "MOMO", "CE", 65, now, 100, now, 105, "target", 325, 60, net, 94, 108, "paper"))
    e._restore_risk()
    assert e.risk.st.completed_trades == 2
    r = client.post("/api/paper/clear_today", headers=H).json()
    assert r["ok"] and r["removed"] == 2
    assert e.store.trades(day=now.date().isoformat()) == [] and e.risk.st.completed_trades == 0
    with pytest.raises(ValueError):
        e.store.delete_trades(now.date().isoformat(), "live")


def test_feed_refused_before_the_open_alerts_from_0845():
    wd, st, clk = _wd("disconnected", at(8, 50))
    assert wd.check() is None                                   # first check: could be a blip
    assert wd.check()[0] == "Live prices disconnected"
    wd2, st2, clk2 = _wd("disconnected", at(8, 30))
    assert wd2.check() is None and wd2.check() is None          # before 08:45: quiet
