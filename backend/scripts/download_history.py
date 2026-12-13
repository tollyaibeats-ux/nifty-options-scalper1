"""Download 1-minute history from Kite (same code the app's Backtest tab uses).

  python -m scripts.download_history --days 365      # needs today's Kite login in the app
"""
from __future__ import annotations

import argparse

from app.backtest_job import HISTORY_DIR, download_history


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=365)
    a = ap.parse_args()
    from app.main import _kite_for_backtest
    kite = _kite_for_backtest()
    if kite is None:
        raise SystemExit("log in to Kite in the app first (Settings → Log in to Kite)")
    info = download_history(kite, a.days, HISTORY_DIR, lambda ph, x: print(f"\r{ph} {x*100:5.1f}%", end=""))
    print("\n", info)


if __name__ == "__main__":
    main()
