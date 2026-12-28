"""Opening scalp backtest: colour of the 09:15 one-minute NIFTY candle decides the side, entry at 09:16
(open of the 09:16 candle), ATM CE if green / ATM PE if red, exit at target, stop, or 09:25 at the latest.

Kite does not keep minute history of expired weekly options, so the option is modelled from NIFTY:
option points ≈ delta × NIFTY points (ATM delta ≈ 0.5). If target and stop are both touched inside the same
minute, the stop is assumed first (conservative). Information only."""
from __future__ import annotations

import json
from datetime import datetime, time, timedelta

SPOT = "NSE:NIFTY 50"
ENTRY_T, EXIT_T = time(9, 16), time(9, 25)
QTY = 195                 # 3 lots × 65
CHARGES = 115.0           # ₹ per round trip, 3 lots, ATM premium ~₹100–200
DELTA = 0.5


def _days(rows):
    by = {}
    for r in rows:
        by.setdefault(r["date"].date(), []).append(r)
    for d in sorted(by):
        yield d, sorted(by[d], key=lambda r: r["date"])


def one_day(cs, target, stop, delta=DELTA, slip=0.0):
    first = next((c for c in cs if c["date"].time() == time(9, 15)), None)
    if first is None or first["close"] == first["open"]:
        return None
    side = 1 if first["close"] > first["open"] else -1
    win = [c for c in cs if ENTRY_T <= c["date"].time() < EXIT_T]
    if not win:
        return None
    entry = float(win[0]["open"])
    tgt_n, stp_n = target / delta, stop / delta          # in NIFTY points
    mfe = mae = 0.0
    out = None
    for c in win:
        fav = side * ((c["high"] if side > 0 else c["low"]) - entry)
        adv = side * (entry - (c["low"] if side > 0 else c["high"]))
        mfe, mae = max(mfe, fav), max(mae, adv)
        if out is None:
            if adv >= stp_n:
                out = ("stop", -stop, c["date"].strftime("%H:%M"))
            elif fav >= tgt_n:
                out = ("target", target, c["date"].strftime("%H:%M"))
    if out is None:
        last = float(win[-1]["close"])
        out = ("time", round(delta * side * (last - entry), 2), win[-1]["date"].strftime("%H:%M"))
    kind, pts, at = out
    pts -= slip
    return {"date": cs[0]["date"].date().isoformat(), "colour": "green" if side > 0 else "red",
            "buy": "CE" if side > 0 else "PE", "entry": entry, "exit": kind, "exit_min": at,
            "opt_pts": round(pts, 2), "rupees": round(pts * QTY - CHARGES),
            "mfe_nifty": round(mfe, 1), "mae_nifty": round(mae, 1)}


def run(rows, target=5.0, stop=5.0, delta=DELTA, slip=0.0):
    trades = [t for _, cs in _days(rows) if (t := one_day(cs, target, stop, delta, slip))]
    n = len(trades)
    if not n:
        return {"trades": 0}
    wins = [t for t in trades if t["rupees"] > 0]
    return {"target": target, "stop": stop, "slip": slip, "trades": n,
            "targets": sum(t["exit"] == "target" for t in trades), "stops": sum(t["exit"] == "stop" for t in trades),
            "timeouts": sum(t["exit"] == "time" for t in trades),
            "win_pct": round(100 * len(wins) / n), "net_rupees": sum(t["rupees"] for t in trades),
            "avg_rupees": round(sum(t["rupees"] for t in trades) / n),
            "red_days": sum(t["colour"] == "red" for t in trades),
            "red_win_pct": round(100 * sum(t["rupees"] > 0 for t in trades if t["colour"] == "red")
                                 / max(1, sum(t["colour"] == "red" for t in trades))),
            "green_win_pct": round(100 * sum(t["rupees"] > 0 for t in trades if t["colour"] == "green")
                                   / max(1, sum(t["colour"] == "green" for t in trades))),
            "followed_10_pct": round(100 * sum(t["mfe_nifty"] >= 10 for t in trades) / n),
            "followed_20_pct": round(100 * sum(t["mfe_nifty"] >= 20 for t in trades) / n),
            "days": trades}


def fetch_minutes(kite, days=120):
    token = kite.ltp([SPOT])[SPOT]["instrument_token"]
    end = datetime.now()
    if end.time() < time(9, 30):
        end = end.replace(hour=0, minute=0, second=0, microsecond=0)
    start, rows, to = end - timedelta(days=days), [], end
    while to > start:                                   # Kite: ≤60 days of minute data per request
        frm = max(start, to - timedelta(days=59))
        rows += kite.historical_data(token, frm, to, "minute")
        to = frm - timedelta(minutes=1)
    seen, out = set(), []
    for r in sorted(rows, key=lambda r: r["date"]):
        if r["date"] not in seen:
            seen.add(r["date"])
            out.append(r)
    return out


def log_report(kite, log, days=120):
    rows = fetch_minutes(kite, days)
    grid = []
    for slip in (0.0, 1.0):
        for tgt in (5, 8, 10):
            for stp in (5, 8, 10):
                r = run(rows, tgt, stp, slip=slip)
                grid.append({k: v for k, v in r.items() if k != "days"})
    for g in grid:
        log.info("open-bt grid %s", json.dumps(g))
    base = run(rows, 5, 5)
    for t in base.get("days", []):
        log.info("open-bt day %s", json.dumps(t))
