"""Records every live tick to data/ticks/YYYY-MM-DD.csv.gz.

Kite keeps no tick history, so this is the only way to build second-by-second
data for testing true scalping later.  Rows are buffered in memory and appended
every few seconds in a background thread, so the trading loop never waits on disk.

Columns: ts (exchange time, IST), symbol, ltp, bid, ask, volume (cumulative day volume), oi
A day of NIFTY + futures + VIX + ~40 options is typically tens of MB compressed.
"""
from __future__ import annotations

import asyncio
import gzip
import logging
from pathlib import Path

log = logging.getLogger("ticks")
HEADER = "ts,symbol,ltp,bid,ask,volume,oi\n"


class TickRecorder:
    def __init__(self, folder: str, flush_every_sec: float = 5.0, max_buffer: int = 20_000):
        self.folder = Path(folder)
        self.flush_every = flush_every_sec
        self.max_buffer = max_buffer
        self.buf: list[str] = []
        self.rows_written = 0
        self.dropped = 0

    def add(self, t) -> None:
        if len(self.buf) >= self.max_buffer:      # disk stalled: never let memory grow without bound
            self.dropped += 1
            return
        self.buf.append(f"{t.ts.isoformat()},{t.symbol},{t.ltp},{t.bid or ''},{t.ask or ''},"
                        f"{t.volume_traded or ''},{t.oi or ''}\n")

    def _write(self, rows: list[str]) -> None:
        by_day: dict[str, list[str]] = {}
        for r in rows:
            by_day.setdefault(r[:10], []).append(r)
        self.folder.mkdir(parents=True, exist_ok=True)
        for day, rs in by_day.items():
            f = self.folder / f"{day}.csv.gz"
            new = not f.exists()
            with gzip.open(f, "at") as g:          # appending makes a multi-member gzip; pandas reads it fine
                if new:
                    g.write(HEADER)
                g.writelines(rs)
        self.rows_written += len(rows)

    async def flush(self) -> None:
        if not self.buf:
            return
        rows, self.buf = self.buf, []
        try:
            await asyncio.to_thread(self._write, rows)
        except Exception as e:
            log.error("tick write failed: %s", e)

    async def run(self) -> None:
        try:
            while True:
                await asyncio.sleep(self.flush_every)
                await self.flush()
        finally:
            if self.buf:
                self._write(self.buf)
                self.buf = []
