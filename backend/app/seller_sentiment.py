"""NIFTY seller sentiment (from nifty_seller_sentiment.py), running inside the app.

Every 15 minutes in market hours it reads NIFTY options (±40 strikes), futures, VIX and – if a
constituents list is present – the NIFTY 50 stocks through the app's own Kite login, works out what
SELLERS (option writers + futures shorts) are doing, and scores it from −100 (call writing dominates,
bearish) to +100 (put writing dominates, bullish).

Differences from the stand-alone script:
  * uses the app's Kite session (no KITE_ACCESS_TOKEN variable); idle when Kite is not logged in
  * files live in the data folder: sentiment_state.json, seller_sentiment.csv, ind_nifty50list.csv
  * when there is no constituents list, the breadth weight is shared out over the other metrics
    (in the script it silently scored 0, capping the score at ±90)
  * information only: it does NOT feed the momentum strategy
"""
from __future__ import annotations

import asyncio
import csv
import datetime as dt
import json
import logging
import math
import time
from pathlib import Path
from typing import Callable, Optional
from zoneinfo import ZoneInfo

log = logging.getLogger("sentiment")

IST = ZoneInfo("Asia/Kolkata")
STEP = 50                 # NIFTY strike gap
NEAR = 10                 # strikes each side of ATM for flow metrics
WIDE = 40                 # strikes each side for PCR / max pain / OI walls
INTERVAL_MIN = 15
SPOT, VIX = "NSE:NIFTY 50", "NSE:INDIA VIX"
BUNDLED_CONSTITUENTS = Path(__file__).parent / "resources" / "ind_nifty50list.csv"
OPEN_T, CLOSE_T = dt.time(9, 15), dt.time(15, 30, 30)

# How much each metric counts toward the final score (sums to 1.0)
WEIGHTS = {
    "oi_flow": 0.25,         # put OI added vs call OI added near ATM
    "option_buildup": 0.20,  # price+OI classification of each near-ATM option
    "fut_buildup": 0.15,     # futures long/short build-up, covering, unwinding
    "pcr": 0.10,             # put-call ratio of open interest
    "orderbook": 0.10,       # futures pending buy vs sell quantity
    "breadth": 0.10,         # constituents up vs down in the last 15 min
    "maxpain": 0.10,         # where max pain sits vs spot
}
FIELDS = ["time", "spot", "score", "label", "seller_comfort", *[f"s_{k}" for k in WEIGHTS], "pcr", "max_pain",
          "resistance", "support", "fut_basis", "fut_state", "d_ce_oi", "d_pe_oi", "adv_dec",
          "straddle_chg_%", "vix_chg_%", "note"]


def clip(x, lo=-1.0, hi=1.0):
    return max(lo, min(hi, x))


def ratio(a, b):
    """(a-b)/(|a|+|b|), safely: +1 if all a, -1 if all b."""
    d = abs(a) + abs(b)
    return (a - b) / d if d else 0.0


# ---------------------------------------------------------------- universe
def load_universe(kite, constituents: Optional[Path], today: dt.date):
    nifty = [i for i in kite.instruments("NFO")
             if i["name"] == "NIFTY" and i["expiry"] and i["expiry"] >= today]
    fut = min((i for i in nifty if i["instrument_type"] == "FUT"), key=lambda i: i["expiry"])
    expiry = min(i["expiry"] for i in nifty if i["instrument_type"] in ("CE", "PE"))
    options = {}
    for i in nifty:
        if i["expiry"] == expiry and i["instrument_type"] in ("CE", "PE"):
            options[(float(i["strike"]), i["instrument_type"])] = "NFO:" + i["tradingsymbol"]
    stocks, missing = [], []
    if constituents and constituents.exists():
        with constituents.open(newline="") as f:
            stocks = ["NSE:" + r["Symbol"].strip() for r in csv.DictReader(f) if r.get("Symbol")]
        try:
            known = {"NSE:" + i["tradingsymbol"] for i in kite.instruments("NSE")}
            missing = [x for x in stocks if x not in known]
            stocks = [x for x in stocks if x in known]
            if missing:
                log.warning("NIFTY 50 list: not found on NSE, skipped: %s", ", ".join(missing))
        except Exception as e:                      # keep the list as is if the check itself fails
            log.warning("could not check the NIFTY 50 list: %s", e)
    return {"missing": [m[4:] for m in missing], "fut": "NFO:" + fut["tradingsymbol"], "expiry": str(expiry), "options": options, "stocks": stocks,
            "day": str(today)}


# ---------------------------------------------------------------- snapshot
def take_snapshot(kite, uni, now: dt.datetime):
    spot = kite.ltp([SPOT])[SPOT]["last_price"]
    atm = round(spot / STEP) * STEP
    strikes = sorted({k for k, _ in uni["options"]})
    wide = [s for s in strikes if abs(s - atm) <= WIDE * STEP]
    syms = [uni["options"][(s, t)] for s in wide for t in ("CE", "PE") if (s, t) in uni["options"]]
    keys = syms + [uni["fut"], SPOT, VIX] + uni["stocks"]

    q = {}
    for i in range(0, len(keys), 500):          # quote() takes max 500 keys
        q.update(kite.quote(keys[i:i + 500]))
        time.sleep(1.1)

    opts = {}
    for (s, t), sym in uni["options"].items():
        if sym in q:
            opts[f"{int(s)}{t}"] = {"ltp": q[sym]["last_price"], "oi": q[sym].get("oi", 0)}
    f = q[uni["fut"]]
    return {
        "time": now.isoformat(timespec="seconds"),
        "date": str(now.date()),
        "expiry": uni["expiry"],
        "spot": q[SPOT]["last_price"], "atm": atm,
        "vix": q.get(VIX, {}).get("last_price"),
        "fut": {"ltp": f["last_price"], "oi": f.get("oi", 0),
                "buy_qty": f.get("buy_quantity", 0), "sell_qty": f.get("sell_quantity", 0)},
        "options": opts,
        "stocks": {s: q[s]["last_price"] for s in uni["stocks"] if s in q},
    }


# ---------------------------------------------------------------- metrics
def max_pain(opts, strikes):
    best, best_pain = None, math.inf
    for k in strikes:
        pain = 0.0
        for s in strikes:
            ce, pe = opts.get(f"{int(s)}CE"), opts.get(f"{int(s)}PE")
            if ce: pain += ce["oi"] * max(0.0, k - s)
            if pe: pain += pe["oi"] * max(0.0, s - k)
        if pain < best_pain:
            best, best_pain = k, pain
    return best


def compute(cur, prev):
    o, spot, atm = cur["options"], cur["spot"], cur["atm"]
    strikes = sorted({int(k[:-2]) for k in o})
    wide = [s for s in strikes if abs(s - atm) <= WIDE * STEP]
    near = [s for s in strikes if abs(s - atm) <= NEAR * STEP]
    m, scores = {}, {}

    # --- static (need only this snapshot)
    ce_oi = sum(o.get(f"{s}CE", {}).get("oi", 0) for s in wide)
    pe_oi = sum(o.get(f"{s}PE", {}).get("oi", 0) for s in wide)
    m["pcr"] = round(pe_oi / ce_oi, 3) if ce_oi else None
    scores["pcr"] = clip((m["pcr"] - 1.0) / 0.5) if m["pcr"] else 0.0

    m["max_pain"] = max_pain(o, wide)
    scores["maxpain"] = clip((m["max_pain"] - spot) / (spot * 0.01)) if m["max_pain"] is not None else 0.0

    if wide:
        m["resistance"] = max(wide, key=lambda s: o.get(f"{s}CE", {}).get("oi", 0))
        m["support"] = max(wide, key=lambda s: o.get(f"{s}PE", {}).get("oi", 0))

    f = cur["fut"]
    scores["orderbook"] = ratio(f["buy_qty"], f["sell_qty"])
    m["fut_basis"] = round(f["ltp"] - spot, 2)

    fresh = prev and prev["date"] == cur["date"] and prev["expiry"] == cur["expiry"]
    if not fresh:
        for k in ("oi_flow", "option_buildup", "fut_buildup", "breadth"):
            scores[k] = 0.0
        m["note"] = "baseline captured; flow metrics start next interval"
        return m, scores, None

    po = prev["options"]

    # --- OI flow near ATM: who is adding positions
    d_ce = sum(o[f"{s}CE"]["oi"] - po[f"{s}CE"]["oi"] for s in near if f"{s}CE" in o and f"{s}CE" in po)
    d_pe = sum(o[f"{s}PE"]["oi"] - po[f"{s}PE"]["oi"] for s in near if f"{s}PE" in o and f"{s}PE" in po)
    m["d_ce_oi"], m["d_pe_oi"] = d_ce, d_pe
    scores["oi_flow"] = ratio(d_pe, d_ce)

    # --- price + OI build-up on every near-ATM option
    bull = bear = 0.0
    for s in near:
        for t in ("CE", "PE"):
            k = f"{s}{t}"
            if k not in o or k not in po:
                continue
            dp, doi = o[k]["ltp"] - po[k]["ltp"], o[k]["oi"] - po[k]["oi"]
            w = abs(doi)
            if dp < 0 and doi > 0:   kind, wt = "writing", 1.0      # sellers adding
            elif dp > 0 and doi < 0: kind, wt = "covering", 1.0     # sellers exiting
            elif dp > 0 and doi > 0: kind, wt = "long", 0.5         # buyers adding
            elif dp < 0 and doi < 0: kind, wt = "unwind", 0.5       # buyers exiting
            else: continue
            # Bullish: put writing, call covering, call long, put unwinding
            bullish = (t, kind) in {("PE", "writing"), ("CE", "covering"), ("CE", "long"), ("PE", "unwind")}
            if bullish: bull += w * wt
            else:       bear += w * wt
    scores["option_buildup"] = ratio(bull, bear)

    # --- futures build-up
    pf = prev["fut"]
    dp, doi = f["ltp"] - pf["ltp"], f["oi"] - pf["oi"]
    if dp > 0 and doi > 0:   m["fut_state"], scores["fut_buildup"] = "long build-up", 1.0
    elif dp > 0 and doi < 0: m["fut_state"], scores["fut_buildup"] = "short covering", 0.5
    elif dp < 0 and doi < 0: m["fut_state"], scores["fut_buildup"] = "long unwinding", -0.5
    elif dp < 0 and doi > 0: m["fut_state"], scores["fut_buildup"] = "short build-up", -1.0
    else:                    m["fut_state"], scores["fut_buildup"] = "flat", 0.0

    # --- breadth over the last interval
    adv = sum(1 for s, p in cur["stocks"].items() if s in prev["stocks"] and p > prev["stocks"][s])
    dec = sum(1 for s, p in cur["stocks"].items() if s in prev["stocks"] and p < prev["stocks"][s])
    m["adv_dec"] = f"{adv}/{dec}" if cur["stocks"] else None
    scores["breadth"] = ratio(adv, dec)

    # --- seller comfort: is premium decaying and volatility falling?
    pa = prev["atm"]
    ce_k, pe_k = f"{pa}CE", f"{pa}PE"
    comfort = None
    if all(k in o and k in po for k in (ce_k, pe_k)):
        st_now = o[ce_k]["ltp"] + o[pe_k]["ltp"]
        st_prev = po[ce_k]["ltp"] + po[pe_k]["ltp"]
        st_chg = (st_now - st_prev) / st_prev * 100 if st_prev else 0
        vix_chg = ((cur["vix"] - prev["vix"]) / prev["vix"] * 100 if cur.get("vix") and prev.get("vix") else 0)
        m["straddle_chg_%"], m["vix_chg_%"] = round(st_chg, 2), round(vix_chg, 2)
        comfort = round(100 * (-math.tanh(st_chg / 2) * 0.6 - math.tanh(vix_chg / 2) * 0.4))
    return m, scores, comfort


def weights(has_breadth: bool) -> dict:
    if has_breadth:
        return WEIGHTS
    rest = {k: v for k, v in WEIGHTS.items() if k != "breadth"}
    tot = sum(rest.values())
    return {k: v / tot for k, v in rest.items()}


def label(score):
    if score >= 40:  return "STRONG BULLISH - put writers in control, calls being covered"
    if score >= 15:  return "MILD BULLISH - sellers leaning to puts"
    if score > -15:  return "NEUTRAL / RANGE - sellers writing both sides"
    if score > -40:  return "MILD BEARISH - sellers leaning to calls"
    return "STRONG BEARISH - call writers in control, puts being covered"


def next_run_time(now):
    nxt = now.replace(second=10, microsecond=0)
    mins = (now.minute // INTERVAL_MIN + 1) * INTERVAL_MIN
    return nxt.replace(minute=0) + dt.timedelta(minutes=mins)


# ---------------------------------------------------------------- service
class SellerSentiment:
    def __init__(self, data_dir: Path, get_kite: Callable[[], object], now: Callable[[], dt.datetime]):
        self.dir = Path(data_dir)
        self.state_file = self.dir / "sentiment_state.json"
        self.log_file = self.dir / "seller_sentiment.csv"
        # a list in the data folder overrides the bundled one (NIFTY 50 as of 30 Sep 2026: BSE in, Wipro out)
        own = self.dir / "ind_nifty50list.csv"
        self.constituents = own if own.exists() else BUNDLED_CONSTITUENTS
        self.get_kite, self.now = get_kite, now
        self.uni = None
        self.last_error = ""
        self.last_run: Optional[dt.datetime] = None
        self._lock = asyncio.Lock()

    def run_once(self) -> dict:
        kite = self.get_kite()
        if kite is None:
            raise RuntimeError("Kite is not logged in")
        now = self.now()
        if self.uni is None or self.uni["day"] != str(now.date()):
            self.uni = load_universe(kite, self.constituents, now.date())
        prev = None
        if self.state_file.exists():
            try:
                prev = json.loads(self.state_file.read_text())
            except ValueError:
                prev = None
        cur = take_snapshot(kite, self.uni, now)
        m, s, comfort = compute(cur, prev)
        w = weights(bool(cur["stocks"]))
        score = round(100 * sum(w[k] * s.get(k, 0.0) for k in w))
        self.dir.mkdir(parents=True, exist_ok=True)
        self.state_file.write_text(json.dumps(cur))
        row = {"time": cur["time"], "spot": cur["spot"], "score": score, "label": label(score),
               "seller_comfort": comfort, **{f"s_{k}": round(v, 2) for k, v in s.items()}, **m}
        new = not self.log_file.exists()
        with self.log_file.open("a", newline="") as fh:
            wr = csv.DictWriter(fh, fieldnames=FIELDS, extrasaction="ignore")
            if new:
                wr.writeheader()
            wr.writerow(row)
        self.last_run, self.last_error = now, ""
        log.info("seller sentiment %+d – %s", score, label(score))
        return row

    async def run_now(self) -> dict:
        async with self._lock:
            try:
                return await asyncio.to_thread(self.run_once)
            except Exception as e:
                self.last_error = str(e)
                raise

    def rows(self, day: Optional[str] = None) -> list[dict]:
        if not self.log_file.exists():
            return []
        day = day or str(self.now().date())
        with self.log_file.open(newline="") as fh:
            return [r for r in csv.DictReader(fh) if r.get("time", "").startswith(day)]

    def status(self) -> dict:
        rows = self.rows()
        return {"latest": rows[-1] if rows else None, "today": rows, "breadth": self.constituents.exists(),
                "stocks": len(self.uni["stocks"]) if self.uni else None,
                "missing": self.uni.get("missing", []) if self.uni else [],
                "last_error": self.last_error, "kite": self.get_kite() is not None,
                "next_run": next_run_time(self.now()).isoformat(timespec="minutes"),
                "weights": weights(self.constituents.exists())}

    async def loop(self) -> None:
        while True:
            now = self.now()
            if now.weekday() < 5 and OPEN_T <= now.time() <= CLOSE_T and self.get_kite() is not None:
                try:
                    await self.run_now()
                except asyncio.CancelledError:
                    raise
                except Exception as e:                       # network blips, token expired ...
                    log.warning("seller sentiment failed: %s", e)
            wake = next_run_time(self.now())
            if wake.time() < OPEN_T:
                wake = wake.replace(hour=9, minute=15)
            await asyncio.sleep(max(1.0, (wake - self.now()).total_seconds()))
