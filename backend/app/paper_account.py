"""Paper challenge account: a fixed starting balance (e.g. ₹50,000) that only grows or shrinks with the net P&L
of paper trades closed on or after the start date. No refills: the balance is what the paper broker lets you
spend, so a trade that costs more than the balance is refused.

Kept in the kv table (survives restarts and the daily 05:50 archiving of paper trades)."""
from __future__ import annotations

import json
from datetime import date, datetime, timedelta
from typing import Optional

KEY = "paper_account"


def _trading_day(d: date, holidays: set) -> bool:
    return d.weekday() < 5 and d.isoformat() not in holidays


class PaperAccount:
    """`days` counts TRADING days (Mon–Fri, minus `holidays` given as YYYY-MM-DD strings)."""

    def __init__(self, store, days: int = 20, holidays: Optional[set] = None):
        self.store, self.days, self.holidays = store, days, set(holidays or ())

    def end_date(self, start: date) -> date:
        d, n = start, 0
        while True:
            if _trading_day(d, self.holidays):
                n += 1
                if n == self.days:
                    return d
            d += timedelta(days=1)

    def trading_day_no(self, start: date, today: date) -> int:
        if today < start:
            return 0
        n, d = 0, start
        while d <= today:
            n += _trading_day(d, self.holidays)
            d += timedelta(days=1)
        return n

    def _get(self) -> Optional[dict]:
        v = self.store.get(KEY)
        return json.loads(v) if v else None

    def _put(self, a: dict) -> None:
        self.store.put(KEY, json.dumps(a))

    def reset(self, capital: float, start: date) -> dict:
        a = {"capital": float(capital), "start": start.isoformat(), "realized": 0.0, "charges": 0.0, "trades": 0,
             "wins": 0, "peak": float(capital), "max_dd": 0.0, "daily": {}, "best": None, "worst": None}
        self._put(a)
        return a

    def on_trade(self, t) -> None:
        """Called for every stored trade; counts paper trades closed on/after the start date."""
        a = self._get()
        if not a or t.mode != "paper" or t.exit_time.date() < date.fromisoformat(a["start"]):
            return
        net = float(t.net_pnl)
        a["realized"] = round(a["realized"] + net, 2)
        a["charges"] = round(a["charges"] + float(t.charges), 2)
        a["trades"] += 1
        a["wins"] += net > 0
        d = t.exit_time.date().isoformat()
        a["daily"][d] = round(a["daily"].get(d, 0.0) + net, 2)
        bal = a["capital"] + a["realized"]
        a["peak"] = max(a["peak"], bal)
        a["max_dd"] = round(max(a["max_dd"], a["peak"] - bal), 2)
        a["best"] = net if a["best"] is None else max(a["best"], net)
        a["worst"] = net if a["worst"] is None else min(a["worst"], net)
        self._put(a)

    def balance(self) -> Optional[float]:
        a = self._get()
        return None if not a else round(a["capital"] + a["realized"], 2)

    def summary(self, today: date) -> Optional[dict]:
        a = self._get()
        if not a:
            return None
        start = date.fromisoformat(a["start"])
        end = self.end_date(start)
        bal = a["capital"] + a["realized"]
        return {**a, "balance": round(bal, 2), "growth_pct": round(100 * a["realized"] / a["capital"], 2),
                "win_pct": round(100 * a["wins"] / a["trades"]) if a["trades"] else None,
                "end": end.isoformat(), "days_total": self.days,
                "day": min(self.days, self.trading_day_no(start, today)),
                "started": today >= start, "finished": today > end}
