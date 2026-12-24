"""First 5-minute NIFTY candle (09:15–09:20) for the last N trading days, from Kite's historical data,
and what NIFTY did after it. Information only."""
from __future__ import annotations

import statistics
from datetime import datetime, time, timedelta

SPOT = "NSE:NIFTY 50"
FIRST = time(9, 15)
HOUR_END = time(10, 15)          # "first hour" window for follow-through


def _sign(x: float) -> int:
    return (x > 0) - (x < 0)


def _day(cs: list[dict], prev_close) -> dict:
    first = cs[0]
    o, h, l, c = (float(first[k]) for k in ("open", "high", "low", "close"))
    rest = cs[1:]
    d = {"date": first["date"].date().isoformat(), "open": o, "high": h, "low": l, "close": c,
         "range": round(h - l, 2), "move": round(c - o, 2),
         "gap": round(o - prev_close, 2) if prev_close is not None else None}
    # which side of the first candle breaks first, and when
    brk, brk_t = None, None
    for x in rest:
        up, dn = float(x["high"]) > h, float(x["low"]) < l
        if up or dn:
            brk = "high" if up and not dn else "low" if dn and not up else (
                "high" if float(x["close"]) >= float(x["open"]) else "low")
            brk_t = x["date"].strftime("%H:%M")
            break
    hour = [x for x in rest if x["date"].time() < HOUR_END]
    hh = max((float(x["high"]) for x in hour), default=h)
    hl = min((float(x["low"]) for x in hour), default=l)
    d.update({
        "break": brk, "break_time": brk_t,
        # best run beyond the first candle in the first hour, on each side
        "hour_up": round(max(0.0, hh - h), 2), "hour_down": round(max(0.0, l - hl), 2),
        # both sides taken out inside the first hour = whipsaw
        "both_broken": hh > h and hl < l,
        "to_1015": round(float(hour[-1]["close"]) - c, 2) if hour else None,
        "day_move": round(float(cs[-1]["close"]) - c, 2),
        "day_close": float(cs[-1]["close"]),
    })
    return d


def summarise(rows: list[dict], days: int) -> dict:
    """rows: Kite 5-minute candles (date, open, high, low, close), oldest first."""
    by_day: dict = {}
    for r in rows:
        by_day.setdefault(r["date"].date(), []).append(r)
    out, prev_close = [], None
    for dd in sorted(by_day):
        cs = sorted(by_day[dd], key=lambda r: r["date"])
        cs = [x for x in cs if x["date"].time() >= FIRST]
        if cs and cs[0]["date"].time() == FIRST:
            out.append(_day(cs, prev_close))
        if cs:
            prev_close = float(cs[-1]["close"])
    out = out[-days:]
    if not out:
        return {"days": [], "count": 0}
    n = len(out)
    rng = [x["range"] for x in out]
    mv = [abs(x["move"]) for x in out]
    green = [x for x in out if x["move"] > 0]
    red = [x for x in out if x["move"] < 0]
    broke = [x for x in out if x["break"]]
    with_colour = [x for x in broke if (x["break"] == "high") == (x["move"] > 0) and x["move"] != 0]
    day_same = [x for x in out if x["move"] != 0 and _sign(x["day_move"]) == _sign(x["move"])]
    hour_same = [x for x in out if x["move"] != 0 and x["to_1015"] is not None and _sign(x["to_1015"]) == _sign(x["move"])]
    gaps = [x for x in out if x["gap"] is not None]
    gap_up = [x for x in gaps if x["gap"] > 20]
    gap_dn = [x for x in gaps if x["gap"] < -20]

    def pct(a, b):
        return round(100 * a / b) if b else None

    def follow(x):                      # run beyond the side that broke first, inside the first hour
        return x["hour_up"] if x["break"] == "high" else x["hour_down"]

    fol = [follow(x) for x in broke]
    return {
        "days": list(reversed(out)), "count": n,
        "avg_range": round(statistics.mean(rng), 1), "median_range": round(statistics.median(rng), 1),
        "max_range": max(rng), "min_range": min(rng), "avg_move": round(statistics.mean(mv), 1),
        "up": len(green), "down": len(red),
        "range_buckets": {"under_30": sum(r < 30 for r in rng), "30_60": sum(30 <= r < 60 for r in rng),
                          "60_plus": sum(r >= 60 for r in rng)},
        "break_high_first": sum(x["break"] == "high" for x in broke),
        "break_low_first": sum(x["break"] == "low" for x in broke),
        "break_with_colour_pct": pct(len(with_colour), len([x for x in broke if x["move"] != 0])),
        "both_sides_first_hour_pct": pct(sum(x["both_broken"] for x in out), n),
        "avg_follow_points": round(statistics.mean(fol), 1) if fol else None,
        "median_follow_points": round(statistics.median(fol), 1) if fol else None,
        "follow_20_plus_pct": pct(sum(f >= 20 for f in fol), len(fol)),
        "hour_same_dir_pct": pct(len(hour_same), len([x for x in out if x["move"] != 0])),
        "day_same_dir_pct": pct(len(day_same), len([x for x in out if x["move"] != 0])),
        "gap_up_days": len(gap_up), "gap_up_red_first_pct": pct(sum(x["move"] < 0 for x in gap_up), len(gap_up)),
        "gap_down_days": len(gap_dn), "gap_down_green_first_pct": pct(sum(x["move"] > 0 for x in gap_dn), len(gap_dn)),
    }


def fetch(kite, days: int = 30) -> dict:
    token = kite.ltp([SPOT])[SPOT]["instrument_token"]
    to = datetime.now()
    if to.time() < time(15, 35):                               # only finished days: today joins after the close
        to = to.replace(hour=0, minute=0, second=0, microsecond=0)
    frm = to - timedelta(days=int(days * 1.6) + 10)           # weekends + holidays; Kite allows 100 days of 5-minute data
    rows = kite.historical_data(token, frm, to, "5minute")
    return summarise(rows, days)


def log_report(kite, log, days: int = 30) -> None:
    """Write the analysis to the server log (one summary line + one line per day)."""
    import json
    r = fetch(kite, days)
    log.info("first-5min summary %s", json.dumps({k: v for k, v in r.items() if k != "days"}))
    for d in r["days"]:
        log.info("first-5min day %s", json.dumps(d))
