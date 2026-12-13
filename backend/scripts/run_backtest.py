"""Command-line version of the in-app backtest (same code as the phone's Backtest tab).

  python -m scripts.run_backtest --source saved --days 365
  python -m scripts.run_backtest --source simulated --days 120
  python -m scripts.run_backtest --source kite --days 365      # needs today's Kite login in the app
"""
from __future__ import annotations

import argparse
import asyncio
import json

from app.backtest_job import REPORT_PATH, BacktestJob
from app.config import Settings


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--source", default="saved", choices=["kite", "saved", "simulated"])
    ap.add_argument("--days", type=int, default=365)
    ap.add_argument("--target-rr", type=float, default=None)
    a = ap.parse_args()
    job = BacktestJob(Settings.from_env())

    def kite():
        from app.main import _kite_for_backtest
        return _kite_for_backtest()
    params = {"source": a.source, "days": a.days}
    if a.target_rr:
        params["target_rr"] = a.target_rr
    job.start(params, kite)
    while job.running:
        print(f"\r{job.state['phase']:<40} {job.state['progress']*100:5.1f}%", end="", flush=True)
        await asyncio.sleep(1)
    print()
    if job.state["status"] != "done":
        raise SystemExit(f"backtest {job.state['status']}: {job.state['error']}")
    r = json.loads(REPORT_PATH.read_text())
    c = r["combined"]["metrics"]
    print(f"ALL STRATEGIES TOGETHER: {c.get('trades', 0)} trades, win {c.get('win_rate')}, net ₹{c.get('net_total')}, "
          f"PF {c.get('profit_factor')}")
    for k, v in r["strategies"].items():
        o = v["walk_forward"]["oos_metrics"]
        verdict = "ELIGIBLE for paper test" if v["walk_forward"]["eligible_for_forward_test"] else "not validated"
        print(f"  {k} {v['name']:<28} OOS {o.get('trades', 0):>4} trades  exp ₹{o.get('expectancy')}  "
              f"PF {o.get('profit_factor')}  -> {verdict}")
    print(f"report: {REPORT_PATH}")


if __name__ == "__main__":
    asyncio.run(main())
