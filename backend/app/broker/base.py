from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Optional

from ..models import OrderUpdate


class BrokerError(Exception):
    pass


class Broker(ABC):
    """Minimal broker surface the engine needs.  All methods are synchronous;
    the engine calls them via ``asyncio.to_thread`` so network I/O never blocks
    the event loop."""

    name: str = "base"
    is_live: bool = False

    @abstractmethod
    def place_order(self, *, symbol: str, side: str, qty: int, order_type: str,
                    price: Optional[float] = None, trigger_price: Optional[float] = None, tag: str = "",
                    exchange: str = "NFO") -> str: ...

    @abstractmethod
    def cancel_order(self, order_id: str) -> None: ...

    @abstractmethod
    def modify_order(self, order_id: str, trigger_price: Optional[float] = None, price: Optional[float] = None) -> None:
        """Change a resting order (used to move the protective stop)."""

    @abstractmethod
    def order_status(self, order_id: str) -> OrderUpdate: ...

    @abstractmethod
    def orders(self) -> list[OrderUpdate]: ...

    @abstractmethod
    def net_positions(self) -> dict[str, int]:
        """Signed intraday quantity per symbol (MIS only)."""

    @abstractmethod
    def available_cash(self) -> float: ...

    @abstractmethod
    def healthy(self) -> bool: ...
