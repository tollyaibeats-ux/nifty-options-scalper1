"""In-app backtesting: download history through YOUR Kite login, run the
walk-forward test for every strategy, and save a report the phone can show.

Runs entirely on your server:
* history comes from Kite's historical API (paid Kite Connect plan) using the
  access token from the daily in-app Kite login – credentials never leave the server
* the heavy work runs in separate worker processes so live/paper trading in the
  same app keeps responding
* one backtest at a time; it can be cancelled from the phone

Data used (1-minute candles): NIFTY 50 spot, INDIA VIX (as implied volatility for
the option-premium model) and continuous near-month NIFTY futures (for volume).
Expired weekly OPTION prices are not available from Kite, so premiums are
modelled – see app/backtest.py.
"""
from __future__ import annotations

import asyncio
import csv
import io
import json
import logging
import multiprocessing
import os
import time
from concurrent.futures import ProcessPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable, Optional

import numpy as np
import pandas as pd

from .backtest import compute_metrics, run_backtest, synthetic_nifty, walk_forward
from .config import Settings, TargetMode
from .filters import load_events
from .strategies import GROUPS, NAMES

log = logging.getLogger("backtest_job")
IST = "Asia/Kolkata"
HISTORY_DIR = Path(os.getenv("HISTORY_DIR", "./data/history"))
REPORT_PATH = Path(os.getenv("BACKTEST_REPORT", "./data/backtest_report.json"))
TRADES_PATH = REPORT_PATH.with_name("backtest_trades.csv")
FILES = {"index": "NIFTY_50.csv", "vix": "INDIA_VIX.csv", "fut": "NIFTY_FUT.csv"}
BACKTESTABLE = list("ABCDEFGHIKL")   # J needs live open interest, which Kite does not keep for expired options


# ============================================================================ data

def _fetch(kite, token: int, days: int, continuous: bool = False, on_chunk: Optional[Callable] = None):
    end = datetime.now()
    start = end - timedelta(days=days)
    frames, to = [], end
    while to > start:
        frm = max(start, to - timedelta(days=59))          # Kite: ≤60 days of minute data per request
        rows = kite.historical_data(token, frm, to, "minute", continuous=continuous)
        if rows:
            frames.append(pd.DataFrame(rows))
        to = frm - timedelta(minutes=1)
        if on_chunk:
            on_chunk()
        time.sleep(0.35)                                    # stay under the historical API rate limit
    if not frames:
        return None
    return pd.concat(frames).drop_duplicates("date").sort_values("date")


def download_history(kite, days: int, out: Path = HISTORY_DIR, progress: Optional[Callable[[str, float], None]] = None,
                     underlying: str = "NIFTY") -> dict:
    """Download NIFTY 50, INDIA VIX and continuous NIFTY futures minute data into CSVs."""
    out.mkdir(parents=True, exist_ok=True)
    chunks_each = max(1, -(-days // 59))
    total, done = 3 * chunks_each, [0]

    def tick():
        done[0] += 1
        if progress:
            progress("downloading from Kite", min(0.99, done[0] / total))

    nse = {i["tradingsymbol"]: i["instrument_token"] for i in kite.instruments("NSE")}
    info = {}
    for key, sym in (("index", "NIFTY 50"), ("vix", "INDIA VIX")):
        if sym not in nse:
            raise RuntimeError(f"{sym} not found in Kite instruments")
        df = _fetch(kite, nse[sym], days, on_chunk=tick)
        if df is None:
            raise RuntimeError(f"Kite returned no history for {sym}")
        df.to_csv(out / FILES[key], index=False)
        info[key] = len(df)
    futs = sorted((i for i in kite.instruments("NFO") if i.get("name") == underlying and i.get("instrument_type") == "FUT"),
                  key=lambda i: i["expiry"])
    try:
        if not futs:
            raise RuntimeError("no NIFTY futures listed")
        df = _fetch(kite, futs[0]["instrument_token"], days, continuous=True, on_chunk=tick)
        if df is None:
            raise RuntimeError("empty")
        df.to_csv(out / FILES["fut"], index=False)
        info["fut"] = len(df)
    except Exception as e:  # continuous minute futures may be unavailable -> fall back to the index
        log.warning("continuous futures unavailable (%s); backtest will use the index without volume", e)
        (out / FILES["fut"]).unlink(missing_ok=True)
        info["fut"] = 0
    return info


def load_csv(p: Path) -> Optional[pd.DataFrame]:
    if not p.exists():
        return None
    df = pd.read_csv(p, parse_dates=["date"])
    idx = pd.DatetimeIndex(df["date"])
    idx = idx.tz_localize(IST) if idx.tz is None else idx.tz_convert(IST)
    return df.set_index(idx)[["open", "high", "low", "close", "volume"]].between_time("09:15", "15:29")


def last_days(df: Optional[pd.DataFrame], days: int) -> Optional[pd.DataFrame]:
    if df is None or df.empty:
        return df
    cutoff = df.index[-1] - pd.Timedelta(days=days)
    return df[df.index >= cutoff]


def load_saved(days: int, folder: Path = HISTORY_DIR):
    fut, idx, vix = (load_csv(folder / FILES[k]) for k in ("fut", "index", "vix"))
    if fut is not None and len(fut):
        df, src = fut, "NIFTY futures (continuous)"
    elif idx is not None and len(idx):
        df, src = idx, "NIFTY 50 index (no volume – volume filters off)"
    else:
        return None, None, None
    return last_days(df, days), last_days(vix, days + 5), src


# ============================================================================ evaluation (runs in worker processes)

def _equity(trades) -> list[dict]:
    by_day: dict[str, float] = {}
    for t in trades:
        k = t.exit_time.date().isoformat()
        by_day[k] = by_day.get(k, 0.0) + t.net_pnl
    eq, out = 0.0, []
    for d in sorted(by_day):
        eq += by_day[d]
        out.append({"date": d, "equity": round(eq, 2)})
    return out


def evaluate_strategy(k: str, df: pd.DataFrame, s: Settings, vix, events, train_days: int, test_days: int) -> dict:
    try:
        os.nice(5)   # keep the trading engine in the main process responsive
    except Exception:
        pass
    from .indicators import build_features
    feats = build_features(df, s.open_settle_minutes)
    ss = s.model_copy(update={"enabled_strategies": [k]})
    full = run_backtest(df, ss, vix, features=feats, events=events)
    wf = walk_forward(df, s, k, train_days, test_days, vix, events, features=feats)
    oos = wf.pop("oos_trades")
    for f in wf["folds"]:
        f["params"] = {**f["params"].get("set", {}), **f["params"].get("ctx", {})}
    return {"name": NAMES[k], "group": GROUPS[k], "full": compute_metrics(full.trades),
            "rejections": dict(sorted(full.rejections.items(), key=lambda x: -x[1])[:6]),
            "walk_forward": wf, "equity_oos": _equity(oos)}


def evaluate_combined(df: pd.DataFrame, s: Settings, vix, events) -> dict:
    """All selected strategies together, exactly as the app trades (one position, ≤3 trades/day)."""
    try:
        os.nice(5)
    except Exception:
        pass
    r = run_backtest(df, s, vix, events=events)
    return {"metrics": compute_metrics(r.trades), "equity": _equity(r.trades), "signals": r.signals,
            "rejections": dict(sorted(r.rejections.items(), key=lambda x: -x[1])[:8]),
            "trades": [t.as_dict() for t in r.trades]}


# ============================================================================ job runner (main process)

class BacktestJob:
    def __init__(self, settings: Settings):
        self.s = settings
        self.task: Optional[asyncio.Task] = None
        self.ex: Optional[ProcessPoolExecutor] = None
        self.cancelled = False
        self.state = {"status": "idle", "phase": "", "progress": 0.0, "error": "", "started": None, "finished": None,
                      "params": None}

    @property
    def running(self) -> bool:
        return self.task is not None and not self.task.done()

    def _set(self, phase: str, progress: Optional[float] = None, **kw):
        self.state["phase"] = phase
        if progress is not None:
            self.state["progress"] = round(max(0.0, min(1.0, progress)), 3)
        self.state.update(kw)

    def start(self, params: dict, kite_factory: Callable[[], Optional[object]]) -> None:
        if self.running:
            raise RuntimeError("a backtest is already running")
        self.cancelled = False
        self.state = {"status": "running", "phase": "starting", "progress": 0.0, "error": "",
                      "started": datetime.now().isoformat(), "finished": None, "params": params}
        self.task = asyncio.create_task(self._run(params, kite_factory))

    def cancel(self) -> None:
        self.cancelled = True
        if self.ex is not None:
            self.ex.shutdown(wait=False, cancel_futures=True)
            for p in list(getattr(self.ex, "_processes", {}).values()):
                try:
                    p.terminate()
                except Exception:
                    pass
        if self.task and not self.task.done():
            self.task.cancel()
        self.state.update(status="cancelled", phase="cancelled", finished=datetime.now().isoformat())

    async def _run(self, p: dict, kite_factory) -> None:
        try:
            await self._run_inner(p, kite_factory)
        except asyncio.CancelledError:
            self.state.update(status="cancelled", phase="cancelled", finished=datetime.now().isoformat())
        except Exception as e:
            log.exception("backtest failed")
            self.state.update(status="error", error=str(e), phase="failed", finished=datetime.now().isoformat())
        finally:
            if self.ex is not None:
                self.ex.shutdown(wait=False, cancel_futures=True)
                self.ex = None

    async def _run_inner(self, p: dict, kite_factory) -> None:
        days = int(p.get("days", 365))
        source = p.get("source", "kite")
        # ------------------------------------------------ 1. data
        if source == "kite":
            kite = kite_factory()
            if kite is None:
                raise RuntimeError("Log in to Kite first (Settings → Log in to Kite). The paid Kite Connect plan "
                                   "is needed for historical data.")
            self._set("downloading from Kite", 0.0)
            loop = asyncio.get_running_loop()
            prog = lambda ph, x: loop.call_soon_threadsafe(self._set, ph, 0.25 * x)
            info = await asyncio.to_thread(download_history, kite, days + 10, HISTORY_DIR, prog)
            log.info("downloaded history %s", info)
        if source == "simulated":
            n = max(30, int(days * 250 / 365))
            df, vix, src = await asyncio.to_thread(synthetic_nifty, n), None, "SIMULATED prices (pipeline check only)"
        else:
            df, vix, src = await asyncio.to_thread(load_saved, days)
            if df is None:
                raise RuntimeError("No saved history yet – run once with 'Download from Kite'.")
        n_days = len(set(df.index.date))
        train = int(p.get("train_days") or max(20, min(60, n_days // 3)))
        test = int(p.get("test_days") or max(5, min(20, n_days // 10)))
        if n_days < train + test:
            raise RuntimeError(f"only {n_days} trading days of data – choose a longer period")

        # ------------------------------------------------ 2. settings for this run (never changes live settings)
        s = self.s
        upd = {}
        if s.max_loss_per_trade is None:
            upd.update(max_position_value=20000, max_loss_per_trade=1200, max_daily_loss=3000, daily_profit_limit=3000)
        if p.get("target_rr"):
            upd.update(target_mode=TargetMode.RISK_MULTIPLE, target_rr=float(p["target_rr"]))
        if "regime_filter" in p:
            upd["regime_filter"] = bool(p["regime_filter"])
        keys = [k for k in (p.get("strategies") or s.enabled_strategies) if k in BACKTESTABLE]
        if not keys:
            raise RuntimeError("choose at least one of strategies A–I (J cannot be backtested)")
        upd["enabled_strategies"] = keys
        s = s.model_copy(update=upd)
        events = load_events(s.events_file)

        # ------------------------------------------------ 3. evaluate in worker processes
        workers = max(1, int(os.getenv("BACKTEST_WORKERS", "1")))
        # "spawn": the server is multi-threaded, and forking a threaded process can deadlock
        self.ex = ProcessPoolExecutor(max_workers=workers, mp_context=multiprocessing.get_context("spawn"))
        loop = asyncio.get_running_loop()
        base = 0.25 if source == "kite" else 0.05
        jobs = {k: loop.run_in_executor(self.ex, evaluate_strategy, k, df, s, vix, events, train, test) for k in keys}
        jobs["ALL"] = loop.run_in_executor(self.ex, evaluate_combined, df, s, vix, events)
        results, total = {}, len(jobs)
        self._set(f"testing strategies (0/{total - 1})", base)
        pending = {fut: k for k, fut in jobs.items()}
        while pending:
            done, _ = await asyncio.wait(pending.keys(), return_when=asyncio.FIRST_COMPLETED)
            for fut in done:
                k = pending.pop(fut)
                results[k] = fut.result()
                n = sum(1 for x in results if x != "ALL")
                self._set(f"testing strategies ({n}/{total - 1})", base + (1 - base) * len(results) / total)
            if self.cancelled:
                return

        # ------------------------------------------------ 4. report
        combined = results.pop("ALL")
        trades = combined.pop("trades")
        report = {
            "generated": datetime.now().isoformat(), "params": p, "synthetic": source == "simulated",
            "data": {"source": source, "underlying": src, "from": str(df.index[0].date()), "to": str(df.index[-1].date()),
                     "trading_days": n_days, "bars": len(df),
                     "iv": "India VIX" if vix is not None and len(vix) else "fixed 13%"},
            "settings": {"target_mode": s.target_mode.value, "target_rr": s.target_rr, "target_amount": s.target_amount,
                         "max_loss_per_trade": s.max_loss_per_trade, "max_lots": s.max_lots,
                         "regime_filter": s.regime_filter, "strike_choice": s.strike_choice,
                         "train_days": train, "test_days": test},
            "premium_model": "Black-Scholes on NIFTY + India VIX as IV + spread & slippage (expired option prices are "
                             "not available from Kite)",
            "combined": combined,
            "strategies": results,
            "not_backtestable": {"J": "Option-chain OI levels need live open interest – judge with paper trading"},
        }
        REPORT_PATH.parent.mkdir(parents=True, exist_ok=True)
        REPORT_PATH.write_text(json.dumps(report, default=str))
        TRADES_PATH.write_text(trades_csv(trades))
        self.state.update(status="done", phase="done", progress=1.0, finished=datetime.now().isoformat())


def trades_csv(trades: list[dict]) -> str:
    buf = io.StringIO()
    cols = ["entry_time", "exit_time", "strategy", "symbol", "side", "qty", "entry_price", "exit_price", "stop", "target",
            "exit_reason", "gross_pnl", "charges", "net_pnl"]
    w = csv.DictWriter(buf, fieldnames=cols, extrasaction="ignore")
    w.writeheader()
    for t in trades:
        w.writerow(t)
    return buf.getvalue()
