"""Paper challenge account: a fixed starting balance (e.g. ₹50,000) that only grows or shrinks with the net P&L
of paper trades closed on or after the start date. No refills: the balance is what the paper broker lets you
spend, so a trade that costs more than the balance is refused.

Kept in the kv table (survives restarts and the daily 05:50 archiving of paper trades)."""
from __future__ import annotations

import json
from datetime import date, datetime, timedelta
from typing import Optional

KEY = "paper_account"


class PaperAccount:
    def __init__(self, store, days: int = 30):
        self.store, self.days = store, days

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
        end = start + timedelta(days=self.days - 1)
        bal = a["capital"] + a["realized"]
        return {**a, "balance": round(bal, 2), "growth_pct": round(100 * a["realized"] / a["capital"], 2),
                "win_pct": round(100 * a["wins"] / a["trades"]) if a["trades"] else None,
                "end": end.isoformat(), "days_total": self.days,
                "day": max(0, min(self.days, (today - start).days + 1)) if today >= start else 0,
                "started": today >= start, "finished": today > end}
