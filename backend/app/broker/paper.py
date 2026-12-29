"""Paper broker: simulates Zerodha order behaviour against live (or simulated) ticks.

* Like the live adapter, it refuses any SELL larger than the long position held,
  so the system can never write (short) an option.

* LIMIT orders fill when the market trades at/through the limit, at the
  worse of (limit, ltp ± slippage) – never better than the limit.
* SL orders (stop-limit) trigger at the trigger price, then behave as a limit.
* Optional random partial fills and rejections to exercise the engine's
  failure handling.
* Orders are only ever filled by ``on_tick`` – never at placement time –
  so the engine must poll for broker-confirmed status exactly as in live mode.
"""
from __future__ import annotations

import itertools
import random
import threading
from typing import Optional

from ..models import OrderUpdate
from .base import Broker, BrokerError


class PaperBroker(Broker):
    name = "paper"
    is_live = False

    def __init__(self, cash: float = 100_000.0, slippage: float = 0.05, partial_fill_prob: float = 0.0,
                 reject_prob: float = 0.0, seed: Optional[int] = None):
        self.cash = cash
        self.cash_fn = None              # when set (paper challenge account), the spendable balance comes from it
        self.slippage = slippage
        self.partial_fill_prob = partial_fill_prob
        self.reject_prob = reject_prob
        self._rng = random.Random(seed)
        self._ids = itertools.count(1)
        self._orders: dict[str, dict] = {}
        self._pos: dict[str, int] = {}
        self._lock = threading.RLock()
        self.up = True
        self.listeners: list = []     # callables(order_id) notified on fills / cancels (like Kite order updates)

    def _notify(self, oid: str) -> None:
        for cb in list(self.listeners):
            try:
                cb(oid)
            except Exception:
                pass

    # ------------------------------------------------------------------ API
    def place_order(self, *, symbol, side, qty, order_type, price=None, trigger_price=None, tag="", exchange="NFO") -> str:
        with self._lock:
            if not self.up:
                raise BrokerError("paper broker down")
            if qty <= 0:
                raise BrokerError("qty must be positive")
            if side == "SELL" and qty > self._pos.get(symbol, 0):
                raise BrokerError(f"refusing SELL {qty} {symbol}: only {self._pos.get(symbol, 0)} held (no option writing)")
            oid = f"P{next(self._ids):08d}"
            status, msg = ("TRIGGER PENDING" if order_type == "SL" else "OPEN"), ""
            if self._rng.random() < self.reject_prob:
                status, msg = "REJECTED", "simulated RMS rejection"
            self._orders[oid] = dict(order_id=oid, symbol=symbol, side=side, qty=qty, order_type=order_type,
                                     price=price, trigger=trigger_price, tag=tag, status=status, msg=msg,
                                     filled=0, avg=0.0, triggered=order_type != "SL")
            return oid

    def cancel_order(self, order_id: str) -> None:
        with self._lock:
            o = self._orders.get(order_id)
            if not o:
                raise BrokerError("unknown order")
            if o["status"] in ("COMPLETE", "REJECTED", "CANCELLED"):
                raise BrokerError(f"order already {o['status']}")
            o["status"] = "CANCELLED"
        self._notify(order_id)

    def modify_order(self, order_id: str, trigger_price=None, price=None) -> None:
        with self._lock:
            o = self._orders.get(order_id)
            if not o:
                raise BrokerError("unknown order")
            if o["status"] not in ("OPEN", "TRIGGER PENDING"):
                raise BrokerError(f"cannot modify: order {o['status']}")
            if o["order_type"] == "SL" and o["triggered"]:
                raise BrokerError("cannot modify: stop already triggered")
            if trigger_price is not None:
                o["trigger"] = round(trigger_price, 2)
            if price is not None:
                o["price"] = round(price, 2)

    def order_status(self, order_id: str) -> OrderUpdate:
        with self._lock:
            o = self._orders[order_id]
            pending = 0 if o["status"] in ("CANCELLED", "REJECTED") else o["qty"] - o["filled"]
            return OrderUpdate(o["order_id"], o["status"], o["filled"], pending, o["avg"], o["msg"], o["tag"])

    def orders(self) -> list[OrderUpdate]:
        return [self.order_status(k) for k in list(self._orders)]

    def net_positions(self) -> dict[str, int]:
        with self._lock:
            return {k: v for k, v in self._pos.items() if v}

    def available_cash(self) -> float:
        if self.cash_fn is not None:
            v = self.cash_fn()
            if v is not None:
                return float(v)
        return self.cash

    def healthy(self) -> bool:
        return self.up

    # ------------------------------------------------------------------ simulation
    def on_tick(self, symbol: str, ltp: float) -> None:
        filled_now: list[str] = []
        with self._lock:
            for o in self._orders.values():
                if o["symbol"] != symbol or o["status"] not in ("OPEN", "TRIGGER PENDING"):
                    continue
                buy = o["side"] == "BUY"
                if not o["triggered"]:
                    if (buy and ltp >= o["trigger"]) or (not buy and ltp <= o["trigger"]):
                        o["triggered"] = True
                        o["status"] = "OPEN"
                    else:
                        continue
                px = ltp + self.slippage if buy else ltp - self.slippage
                lim = o["price"]
                if lim is not None:
                    if (buy and ltp > lim) or (not buy and ltp < lim):
                        continue
                    px = min(px, lim) if buy else max(px, lim)
                remaining = o["qty"] - o["filled"]
                q = remaining
                if remaining > 1 and self._rng.random() < self.partial_fill_prob:
                    q = max(1, remaining // 2)
                o["avg"] = round((o["avg"] * o["filled"] + px * q) / (o["filled"] + q), 4)
                o["filled"] += q
                self._pos[symbol] = self._pos.get(symbol, 0) + (q if buy else -q)
                if o["filled"] == o["qty"]:
                    o["status"] = "COMPLETE"
                filled_now.append(o["order_id"])
        for oid in filled_now:
            self._notify(oid)
