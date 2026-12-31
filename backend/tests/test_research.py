"""Research study: library builds, simulation has no look-ahead (entry at the next open), costs are charged."""
import numpy as np
import pandas as pd

from app.research import Exit, families, metrics, prep, simulate


def synth(days=25, seed=3):
    rng = np.random.default_rng(seed)
    rows, px = [], 24000.0
    for d in pd.bdate_range("2026-11-02", periods=days):
        t = pd.Timestamp(d) + pd.Timedelta(hours=9, minutes=15)
        for k in range(375):
            o = px
            px += rng.normal(0, 6)
            rows.append((t + pd.Timedelta(minutes=k), o, max(o, px) + 2, min(o, px) - 2, px, 30000, px - 30, 13.0))
    return pd.DataFrame(rows, columns=["date", "open", "high", "low", "close", "volume", "spot", "vix_prev"])


def test_library_and_simulation():
    d = prep(synth())
    lib = families(d)
    assert len({f for f, *_ in lib}) >= 40 and len(lib) >= 85
    lo = np.zeros(len(d), bool)
    sh = np.zeros(len(d), bool)
    i = int(np.flatnonzero((d["tod"] == 600).to_numpy())[0])          # a 10:00 signal on day 1
    lo[i] = True
    tr = simulate(d, lo, sh, Exit(skip_expiry=False))
    assert len(tr) == 1
    day, tod, side, res, opt, net, held = tr[0]
    assert side == 1 and tod == 600 and res in ("stop", "target", "time")
    assert net < opt * 195                                             # charges + slippage taken off
    m = metrics(tr, 25)
    assert m["trades"] == 1
