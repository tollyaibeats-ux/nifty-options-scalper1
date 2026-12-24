"""First 5-minute NIFTY candle (09:15–09:20) for the last N trading days, from Kite's historical data.
Information only."""
from __future__ import annotations

import statistics
from datetime import datetime, time, timedelta

SPOT = "NSE:NIFTY 50"
FIRST = time(9, 15)


def summarise(rows: list[dict], days: int) -> dict:
    """rows: Kite 5-minute candles (date, open, high, low, close), oldest first."""
    by_day: dict = {}
    for r in rows:
        ts = r["date"]
        by_day.setdefault(ts.date(), []).append(r)
    out, prev_close = [], None
    for d in sorted(by_day):
        cs = sorted(by_day[d], key=lambda r: r["date"])
        first = next((c for c in cs if c["date"].time() == FIRST), None)
        if first is not None:
            o, h, l, c = (float(first[k]) for k in ("open", "high", "low", "close"))
            out.append({"date": d.isoformat(), "open": o, "high": h, "low": l, "close": c,
                        "range": round(h - l, 2), "move": round(c - o, 2),
                        "gap": round(o - prev_close, 2) if prev_close is not None else None})
        prev_close = float(cs[-1]["close"])
    out = out[-days:]
    if not out:
        return {"days": [], "count": 0}
    rng = [x["range"] for x in out]
    mv = [abs(x["move"]) for x in out]
    return {
        "days": list(reversed(out)), "count": len(out),
        "avg_range": round(statistics.mean(rng), 1), "median_range": round(statistics.median(rng), 1),
        "max_range": max(rng), "min_range": min(rng),
        "avg_move": round(statistics.mean(mv), 1),
        "up": sum(1 for x in out if x["move"] > 0), "down": sum(1 for x in out if x["move"] < 0),
    }


def fetch(kite, days: int = 30) -> dict:
    token = kite.ltp([SPOT])[SPOT]["instrument_token"]
    to = datetime.now()
    frm = to - timedelta(days=int(days * 1.6) + 10)           # weekends + holidays; Kite allows 100 days of 5-minute data
    rows = kite.historical_data(token, frm, to, "5minute")
    return summarise(rows, days)
