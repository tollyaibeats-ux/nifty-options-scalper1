"""Persistence (SQLAlchemy Core): SQLite by default, PostgreSQL via DATABASE_URL.

Tables
  trades         completed round trips (only broker-confirmed fills)
  order_audit    every order request / response / status change (append-only)
  events         engine events and alerts
  kv             small settings; secrets are stored Fernet-encrypted
"""
from __future__ import annotations

import json
import os
from datetime import datetime
from typing import Optional

from sqlalchemy import (Column, DateTime, Float, Integer, MetaData, String, Table, Text, create_engine, insert,
                        select, delete, func)

from .models import TradeRecord

meta = MetaData()

trades = Table("trades", meta,
               Column("id", Integer, primary_key=True), Column("day", String(10), index=True),
               Column("symbol", String(40)), Column("strategy", String(4)), Column("side", String(4)),
               Column("qty", Integer), Column("entry_time", DateTime(timezone=True)), Column("entry_price", Float),
               Column("exit_time", DateTime(timezone=True)), Column("exit_price", Float), Column("exit_reason", String(20)),
               Column("gross_pnl", Float), Column("charges", Float), Column("net_pnl", Float),
               Column("stop", Float), Column("target", Float), Column("mode", String(8)))

order_audit = Table("order_audit", meta,
                    Column("id", Integer, primary_key=True), Column("ts", DateTime(timezone=True)),
                    Column("mode", String(8)), Column("intent", String(40), index=True), Column("action", String(20)),
                    Column("order_id", String(40)), Column("payload", Text))

events = Table("events", meta,
               Column("id", Integer, primary_key=True), Column("ts", DateTime(timezone=True)),
               Column("level", String(8)), Column("message", Text))

kv = Table("kv", meta, Column("k", String(64), primary_key=True), Column("v", Text))


class Store:
    def __init__(self, url: str):
        if url.startswith("sqlite:///./"):
            os.makedirs(os.path.dirname(url.replace("sqlite:///", "")) or ".", exist_ok=True)
        self.engine = create_engine(url, future=True)
        meta.create_all(self.engine)
        self.after_trade = None          # callback(TradeRecord) – the paper challenge account

    def add_trade(self, t: TradeRecord) -> int:
        with self.engine.begin() as c:
            r = c.execute(insert(trades).values(day=t.entry_time.date().isoformat(), symbol=t.symbol,
                                                strategy=t.strategy, side=t.side, qty=t.qty, entry_time=t.entry_time,
                                                entry_price=t.entry_price, exit_time=t.exit_time, exit_price=t.exit_price,
                                                exit_reason=t.exit_reason, gross_pnl=t.gross_pnl, charges=t.charges,
                                                net_pnl=t.net_pnl, stop=t.stop, target=t.target, mode=t.mode))
            rid = r.inserted_primary_key[0]
        if self.after_trade:
            try:
                self.after_trade(t)
            except Exception:              # the account must never break trade recording
                import logging
                logging.getLogger("store").exception("paper account update failed")
        return rid

    def delete_all_paper(self) -> int:
        """Remove every PAPER trade (fresh start of the paper account). Never touches live."""
        with self.engine.begin() as c:
            return c.execute(delete(trades).where(trades.c.mode == "paper")).rowcount

    def delete_trades(self, day: str, mode: str) -> int:
        """Remove one day's trades of one mode (used to wipe PAPER practice trades). Never touches live."""
        if mode == "live":
            raise ValueError("live trade history is never deleted")
        from sqlalchemy import delete
        with self.engine.begin() as c:
            return c.execute(delete(trades).where(trades.c.day == day, trades.c.mode == mode)).rowcount

    def trades(self, day: Optional[str] = None, mode: Optional[str] = None, limit: int = 500) -> list[TradeRecord]:
        q = select(trades).order_by(trades.c.id.desc()).limit(limit)
        if day:
            q = q.where(trades.c.day == day)
        if mode:
            q = q.where(trades.c.mode == mode)
        with self.engine.connect() as c:
            rows = c.execute(q).mappings().all()
        out = []
        for r in rows:
            d = dict(r)
            d.pop("day")
            out.append(TradeRecord(**d))
        return list(reversed(out))

    def audit(self, ts: datetime, mode: str, intent: str, action: str, order_id: str = "", payload: dict | None = None):
        with self.engine.begin() as c:
            c.execute(insert(order_audit).values(ts=ts, mode=mode, intent=intent, action=action, order_id=order_id,
                                                 payload=json.dumps(payload or {}, default=str)))

    def intent_exists(self, intent: str) -> bool:
        with self.engine.connect() as c:
            n = c.execute(select(func.count()).select_from(order_audit).where(
                order_audit.c.intent == intent, order_audit.c.action == "place")).scalar()
        return bool(n)

    def event(self, ts: datetime, level: str, message: str) -> None:
        with self.engine.begin() as c:
            c.execute(insert(events).values(ts=ts, level=level, message=message))

    def recent_events(self, n: int = 50) -> list[dict]:
        with self.engine.connect() as c:
            rows = c.execute(select(events).order_by(events.c.id.desc()).limit(n)).mappings().all()
        return [{"ts": r["ts"].isoformat() if r["ts"] else None, "level": r["level"], "message": r["message"]} for r in rows]

    def put(self, k: str, v: str) -> None:
        with self.engine.begin() as c:
            c.execute(delete(kv).where(kv.c.k == k))
            c.execute(insert(kv).values(k=k, v=v))

    def get(self, k: str) -> Optional[str]:
        with self.engine.connect() as c:
            return c.execute(select(kv.c.v).where(kv.c.k == k)).scalar()
