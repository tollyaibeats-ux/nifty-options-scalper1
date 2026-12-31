"""Backtest of the Breakout alerts on NIFTY futures 1-minute candles (Kite continuous futures data).

Limits of minute data: the live-tick rules are checked once per candle, at its close (ltp = close, the candle's
full volume), so real alerts can come earlier inside the minute. The option is modelled as 0.6 × the futures move
(1-strike ITM), followed for the next 2 candles: +14 / −8 option points, whichever first; if both fall inside one
candle the stop is assumed first. 3 lots, ₹115 charges a trade, optional 1-point slippage."""
from __future__ import annotations

import json
from datetime import datetime, time, timedelta

from .breakout import BreakoutCfg, BreakoutScanner

QTY, CHARGES = 195, 115.0


def _days(rows):
    by = {}
    for r in rows:
        by.setdefault(r["date"].date(), []).append(r)
    for d in sorted(by):
        yield d, sorted(by[d], key=lambda r: r["date"])


def run(rows, cfg: BreakoutCfg | None = None, slip: float = 0.0, first_only: bool = False,
        morning_only: bool = False) -> dict:
    cfg = cfg or BreakoutCfg()
    trades = []
    for d, cs in _days(rows):
        bars = [dict(ts=c["date"], open=float(c["open"]), high=float(c["high"]), low=float(c["low"]),
                     close=float(c["close"]), volume=float(c.get("volume") or 0)) for c in cs
                if time(9, 15) <= c["date"].time() <= time(15, 29)]
        sc = BreakoutScanner(cfg)
        for i in range(len(bars)):
            live = bars[i]
            now = live["ts"] + timedelta(seconds=59)
            a = sc.evaluate(now, bars[:i], live, live["close"], spot=live["close"])
            if a is None:
                continue
            if morning_only and live["ts"].time() >= time(11, 0):
                continue
            if first_only and any(t["date"] == d.isoformat() for t in trades):
                continue
            sign = 1 if a.side == "CE" else -1
            entry = live["close"]
            res, pts, best, worst = None, 0.0, 0.0, 0.0
            nxt = bars[i + 1:] if cfg.hold_sec <= 0 else bars[i + 1:i + 1 + max(1, cfg.hold_sec // 60)]
            mins = 0
            for b in nxt:
                mins += 1
                fav = cfg.delta * sign * ((b["high"] if sign > 0 else b["low"]) - entry)
                adv = cfg.delta * sign * (entry - (b["low"] if sign > 0 else b["high"]))
                best, worst = max(best, fav), max(worst, adv)
                if adv >= cfg.sl_pts:
                    res, pts = "stop", -cfg.sl_pts
                    break
                if fav >= cfg.target_pts:
                    res, pts = "target", cfg.target_pts
                    break
            if res is None and nxt:
                res, pts = "time", round(cfg.delta * sign * (nxt[-1]["close"] - entry), 2)
            if res is None:
                continue
            pts -= slip
            trades.append({"date": d.isoformat(), "time": live["ts"].strftime("%H:%M"), "side": a.side,
                           "fut": entry, "vol_x": a.vol_x, "result": res, "opt_pts": round(pts, 2),
                           "rupees": round(pts * QTY - CHARGES), "best": round(best, 1), "worst": round(worst, 1),
                           "minutes": mins})
    n = len(trades)
    days = len({t["date"] for t in trades})
    out = {"slip": slip, "alerts": n, "days_with_alerts": days,
           "targets": sum(t["result"] == "target" for t in trades),
           "stops": sum(t["result"] == "stop" for t in trades),
           "timeouts": sum(t["result"] == "time" for t in trades)}
    if n:
        out.update({"win_pct": round(100 * sum(t["rupees"] > 0 for t in trades) / n),
                    "net_rupees": sum(t["rupees"] for t in trades),
                    "avg_rupees": round(sum(t["rupees"] for t in trades) / n),
                    "ce": sum(t["side"] == "CE" for t in trades), "pe": sum(t["side"] == "PE" for t in trades),
                    "morning": sum(t["time"] < "11:00" for t in trades)})
        hit = sorted(t["minutes"] for t in trades if t["result"] == "target")
        if hit:
            out.update({"target_minutes_median": hit[len(hit) // 2],
                        "target_within_5min": sum(m <= 5 for m in hit), "target_within_15min": sum(m <= 15 for m in hit)})
    out["trades"] = trades
    return out


def fetch_fut_minutes(kite, days=60):
    """Near-month NIFTY futures, continuous series (spans expiries)."""
    from datetime import date
    inst = [i for i in kite.instruments("NFO") if i["name"] == "NIFTY" and i["instrument_type"] == "FUT"
            and i["expiry"] >= date.today()]
    tok = min(inst, key=lambda i: i["expiry"])["instrument_token"]
    end = datetime.now()
    if end.time() < time(15, 35):
        end = end.replace(hour=0, minute=0, second=0, microsecond=0)
    start, rows, to = end - timedelta(days=days), [], end
    while to > start:
        frm = max(start, to - timedelta(days=29))
        try:
            rows += kite.historical_data(tok, frm, to, "minute", continuous=True)
        except Exception:
            rows += kite.historical_data(tok, frm, to, "minute")      # current contract only
        to = frm - timedelta(minutes=1)
    seen, out = set(), []
    for r in sorted(rows, key=lambda r: r["date"]):
        if r["date"] not in seen:
            seen.add(r["date"])
            out.append(r)
    return out


def log_report(kite, log, days=60):
    rows = fetch_fut_minutes(kite, days)
    log.info("breakout-bt data %d candles, %d days", len(rows), len({r["date"].date() for r in rows}))
    for stp in (5.0, 8.0):                                  # no time limit: target, stop or end of day
        for tgt in (7.0, 8.0):
            for name, fo, mo in (("all", False, False), ("first", True, False), ("morning", False, True),
                                 ("first+morning", True, True)):
                for slip in (0.0, 1.0):
                    r = run(rows, BreakoutCfg(target_pts=tgt, sl_pts=stp, hold_sec=0), slip=slip,
                            first_only=fo, morning_only=mo)
                    keep = ("alerts", "targets", "stops", "win_pct", "net_rupees", "avg_rupees", "target_minutes_median")
                    log.info("breakout-bt v2 %s", json.dumps({"stop": stp, "target": tgt, "filter": name, "slip": slip,
                                                               **{k: r.get(k) for k in keep}}))
    for slip in (0.0, 1.0):
        r = run(rows, slip=slip)
        log.info("breakout-bt summary %s", json.dumps({k: v for k, v in r.items() if k != "trades"}))
    for t in run(rows)["trades"]:
        log.info("breakout-bt trade %s", json.dumps(t))
