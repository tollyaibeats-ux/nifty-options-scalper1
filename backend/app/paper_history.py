"""Day-wise archive of PAPER trades.

Every morning (from 05:50 IST, or at the next start-up if the server was down) all paper trades from
earlier days are written to ``data/paper_history/<day>/`` – ``trades.csv`` plus that day's lines of the
momentum journal – and then removed from the live database, so the app starts each trading day clean.
Live trades are never archived away or deleted.
"""
from __future__ import annotations

import csv
import io
import json
import logging
from datetime import date, datetime, time
from pathlib import Path
from typing import Optional

log = logging.getLogger("paper_history")

ROLL_AT = time(5, 50)
COLS = ["entry_time", "exit_time", "strategy", "symbol", "side", "qty", "entry_price", "exit_price", "stop",
        "target", "exit_reason", "gross_pnl", "charges", "net_pnl"]


def _csv(rows: list[dict]) -> str:
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=COLS, extrasaction="ignore")
    w.writeheader()
    for r in rows:
        w.writerow(r)
    return buf.getvalue()


class PaperHistory:
    def __init__(self, store, root: Path, journal: Path):
        self.store, self.root, self.journal = store, Path(root), Path(journal)

    def archive(self, before: Optional[date] = None) -> list[str]:
        """Move paper trades of every day < ``before`` (None = ALL days) into the day-wise archive.
        Returns the days archived. Appends if a day was partly archived before."""
        trades = self.store.trades(mode="paper", limit=1_000_000)
        by_day: dict[str, list[dict]] = {}
        for t in trades:
            d = t.exit_time.date()
            if before is None or d < before:
                by_day.setdefault(d.isoformat(), []).append(t.as_dict())
        jlines: dict[str, list[str]] = {}
        rest: list[str] = []
        if self.journal.exists():
            for ln in self.journal.read_text().splitlines():
                try:
                    row = json.loads(ln)
                    d = str(row.get("exit_time", ""))[:10]
                    mode = row.get("mode")
                except Exception:
                    rest.append(ln)
                    continue
                if mode == "paper" and d and (before is None or date.fromisoformat(d) < before):
                    jlines.setdefault(d, []).append(ln)
                else:
                    rest.append(ln)
        days = sorted(set(by_day) | set(jlines))
        for d in days:
            folder = self.root / d
            folder.mkdir(parents=True, exist_ok=True)
            rows = sorted(by_day.get(d, []), key=lambda r: r["entry_time"])
            if rows:
                f = folder / "trades.csv"
                if f.exists():                       # partly archived earlier: keep old rows, add new ones
                    old = list(csv.DictReader(f.open()))
                    rows = old + rows
                f.write_text(_csv(rows))
            if jlines.get(d):
                with (folder / "momentum_journal.jsonl").open("a") as fh:
                    fh.write("".join(x + "\n" for x in jlines[d]))
        for d in by_day:                             # only after the files are safely written
            self.store.delete_trades(d, "paper")
        if jlines:
            self.journal.write_text("".join(x + "\n" for x in rest))
        if days:
            log.warning("archived paper trades of %s", ", ".join(days))
        return days

    def roll_if_due(self, now: datetime) -> list[str]:
        """Daily: from 05:50 IST archive everything before today."""
        if now.time() < ROLL_AT:
            return []
        return self.archive(before=now.date())

    def days(self) -> list[dict]:
        out = []
        if not self.root.exists():
            return out
        for folder in sorted(self.root.iterdir(), reverse=True):
            f = folder / "trades.csv"
            if not f.is_file():
                continue
            rows = list(csv.DictReader(f.open()))
            net = sum(float(r.get("net_pnl") or 0) for r in rows)
            wins = sum(1 for r in rows if float(r.get("net_pnl") or 0) > 0)
            out.append({"day": folder.name, "trades": len(rows), "wins": wins, "net": round(net, 2),
                        "journal": (folder / "momentum_journal.jsonl").is_file()})
        return out

    def file(self, day: str, name: str) -> Optional[Path]:
        if name not in ("trades.csv", "momentum_journal.jsonl"):
            return None
        try:
            date.fromisoformat(day)
        except ValueError:
            return None
        p = self.root / day / name
        return p if p.is_file() else None
