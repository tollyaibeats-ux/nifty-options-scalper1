"""Paper auto-trading switches itself back on after a restart (deploy / Kite login / crash)."""
from tests.test_engine import make


def _restart(e, simulated=False):
    e.running = False                       # a fresh engine always starts with auto-trading off
    e.feed.is_simulated = simulated         # instance attribute: does not leak into other tests
    e._auto_resume()


def test_resumes_after_restart_when_it_was_on(tmp_path):
    e, feed, broker = make(tmp_path)
    e.start_trading()
    assert e.store.get("auto_on:paper") == "1"
    _restart(e)
    assert e.running


def test_on_by_default_when_never_set(tmp_path):
    e, feed, broker = make(tmp_path)
    _restart(e)
    assert e.running


def test_not_on_simulated_prices(tmp_path):
    e, feed, broker = make(tmp_path)
    e.start_trading()
    _restart(e, simulated=True)
    assert not e.running


def test_emergency_stop_keeps_it_off(tmp_path):
    import asyncio
    e, feed, broker = make(tmp_path)
    e.start_trading()
    asyncio.run(e.emergency_stop())
    _restart(e)
    assert not e.running
    e.start_trading()                       # pressing Start again re-arms it
    _restart(e)
    e.store.put(f"halt:paper:{e.now().date().isoformat()}", "")
    _restart(e)
    assert e.running


def test_never_for_live(tmp_path):
    e, feed, broker = make(tmp_path)
    e.start_trading()
    e.mode = "live"
    _restart(e)
    assert not e.running
