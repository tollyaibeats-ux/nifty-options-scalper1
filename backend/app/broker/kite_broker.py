"""Zerodha Kite Connect adapter (live orders).

Notes
-----
* Regulatory: since 1 April 2026 Zerodha only accepts API orders from a static
  IP whitelisted in your Kite developer console.  Run this server on that IP.
* NIFTY options on NFO, product MIS (intraday), LIMIT / SL types only.
  Marketable limits are used instead of MARKET orders so the worst fill is bounded.
* BUY side only: the engine only ever sends BUY to open and SELL to close a
  long option position it already holds.  ``place_order`` refuses a SELL that
  would exceed the long quantity the broker reports (no accidental writing).
* ``tag`` (≤20 chars) carries the engine's idempotency key, so a restart can
  find orders it already sent.
* Rate limits: Kite allows ~10 orders/sec; this engine sends a handful per day.
"""
from __future__ import annotations

import time
from typing import Optional

from ..models import OrderUpdate
from .base import Broker, BrokerError


class KiteBroker(Broker):
    name = "kite"
    is_live = True

    def __init__(self, kite, exchange: str = "NFO", algo_id: Optional[str] = None):
        self.kite = kite
        self.exchange = exchange
        self.algo_id = algo_id
        self._health_ts = 0.0
        self._health = False

    def place_order(self, *, symbol, side, qty, order_type, price=None, trigger_price=None, tag="", exchange=None) -> str:
        k = self.kite
        params = dict(variety=k.VARIETY_REGULAR, exchange=exchange or self.exchange, tradingsymbol=symbol,
                      transaction_type=side, quantity=int(qty), product=k.PRODUCT_MIS,
                      order_type={"LIMIT": k.ORDER_TYPE_LIMIT, "SL": k.ORDER_TYPE_SL}[order_type],
                      validity=k.VALIDITY_DAY, tag=tag[:20] or None)
        if price is not None:
            params["price"] = round(price, 2)
        if trigger_price is not None:
            params["trigger_price"] = round(trigger_price, 2)
        if self.algo_id:
            params["algo_id"] = self.algo_id
        if side == "SELL":
            held = self.net_positions().get(symbol, 0)
            if held <= 0:
                raise BrokerError(f"refusing SELL {symbol}: no long position (would write an option)")
            if qty > held:
                raise BrokerError(f"refusing SELL {qty} {symbol}: only {held} held")
        try:
            return str(k.place_order(**params))
        except Exception as e:  # kiteconnect raises typed exceptions; normalise
            raise BrokerError(f"place_order failed: {e}") from e

    def modify_order(self, order_id: str, trigger_price=None, price=None) -> None:
        k = self.kite
        params = dict(variety=k.VARIETY_REGULAR, order_id=order_id, order_type=k.ORDER_TYPE_SL)
        if trigger_price is not None:
            params["trigger_price"] = round(trigger_price, 2)
        if price is not None:
            params["price"] = round(price, 2)
        try:
            k.modify_order(**params)
        except Exception as e:
            raise BrokerError(f"modify failed: {e}") from e

    def cancel_order(self, order_id: str) -> None:
        try:
            self.kite.cancel_order(variety=self.kite.VARIETY_REGULAR, order_id=order_id)
        except Exception as e:
            raise BrokerError(f"cancel failed: {e}") from e

    @staticmethod
    def _to_update(o: dict) -> OrderUpdate:
        return OrderUpdate(order_id=str(o["order_id"]), status=o.get("status", ""),
                           filled_qty=int(o.get("filled_quantity") or 0),
                           pending_qty=int(o.get("pending_quantity") or 0),
                           avg_price=float(o.get("average_price") or 0.0),
                           status_message=o.get("status_message") or "", tag=o.get("tag") or "")

    def order_status(self, order_id: str) -> OrderUpdate:
        try:
            hist = self.kite.order_history(order_id)
        except Exception as e:
            raise BrokerError(f"order_history failed: {e}") from e
        if not hist:
            raise BrokerError("empty order history")
        return self._to_update(hist[-1])

    def orders(self) -> list[OrderUpdate]:
        try:
            return [self._to_update(o) for o in self.kite.orders()]
        except Exception as e:
            raise BrokerError(f"orders failed: {e}") from e

    def net_positions(self) -> dict[str, int]:
        try:
            net = self.kite.positions()["net"]
        except Exception as e:
            raise BrokerError(f"positions failed: {e}") from e
        return {p["tradingsymbol"]: int(p["quantity"]) for p in net
                if p.get("product") == "MIS" and p.get("exchange") == self.exchange and int(p["quantity"]) != 0}

    def available_cash(self) -> float:
        try:
            m = self.kite.margins("equity")
            return float(m["available"].get("live_balance", m.get("net", 0.0)))
        except Exception as e:
            raise BrokerError(f"margins failed: {e}") from e

    def healthy(self) -> bool:
        if time.time() - self._health_ts < 15:
            return self._health
        try:
            self.kite.profile()
            self._health = True
        except Exception:
            self._health = False
        self._health_ts = time.time()
        return self._health
