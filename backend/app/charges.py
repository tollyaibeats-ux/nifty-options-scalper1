"""Zerodha charge model for BUYING NSE index options (NIFTY), intraday.

A round trip is always: BUY the option, then SELL it.

Rates (verify at https://zerodha.com/charges – they change):
  brokerage      flat ₹20 per executed order (₹40 if cash collateral < 50%)
  STT            0.15% of premium on the SELL side (from 1 Apr 2026)
  exchange txn   NSE 0.03553% of premium turnover
  SEBI fee       ₹10 per crore
  stamp duty     0.003% on the buy side
  GST            18% on (brokerage + exchange txn + SEBI fee)
Slippage is modelled separately (₹ per unit per side).
"""
from __future__ import annotations

from dataclasses import asdict, dataclass

STT_SELL_PCT = 0.0015
EXCHANGE_TXN_PCT = 0.0003553
SEBI_PER_RUPEE = 10 / 1e7
STAMP_BUY_PCT = 0.00003
GST_PCT = 0.18


@dataclass
class ChargeBreakdown:
    brokerage: float
    stt: float
    exchange: float
    sebi: float
    stamp: float
    gst: float
    slippage: float

    @property
    def total(self) -> float:
        return self.brokerage + self.stt + self.exchange + self.sebi + self.stamp + self.gst + self.slippage

    def as_dict(self) -> dict:
        d = {k: round(v, 4) for k, v in asdict(self).items()}
        d["total"] = round(self.total, 4)
        return d


def option_charges(buy_premium: float, sell_premium: float, qty: int, brokerage_per_order: float = 20.0,
                   slippage_per_side: float = 0.0, exchange_txn_pct: float = EXCHANGE_TXN_PCT) -> ChargeBreakdown:
    buy_val = buy_premium * qty
    sell_val = sell_premium * qty
    turnover = buy_val + sell_val
    brokerage = 2 * brokerage_per_order
    stt = STT_SELL_PCT * sell_val
    exchange = exchange_txn_pct * turnover
    sebi = SEBI_PER_RUPEE * turnover
    stamp = STAMP_BUY_PCT * buy_val
    gst = GST_PCT * (brokerage + exchange + sebi)
    return ChargeBreakdown(brokerage, stt, exchange, sebi, stamp, gst, 2 * slippage_per_side * qty)


def net_pnl(entry: float, exit_: float, qty: int, slippage_per_side: float = 0.0,
            brokerage_per_order: float = 20.0) -> tuple[float, ChargeBreakdown]:
    """Net P&L of a bought option: buy at ``entry``, sell at ``exit_``."""
    ch = option_charges(entry, exit_, qty, brokerage_per_order, slippage_per_side)
    return (exit_ - entry) * qty - ch.total, ch


def net_pnl_legs(entry: float, legs: list[tuple[int, float]], brokerage_per_order: float = 20.0
                 ) -> tuple[float, ChargeBreakdown]:
    """Net P&L when one buy is sold in several pieces [(qty, price), ...] (one buy order, one sell order per leg)."""
    qty = sum(q for q, _ in legs)
    buy_val = entry * qty
    sell_val = sum(q * px for q, px in legs)
    turnover = buy_val + sell_val
    brokerage = brokerage_per_order * (1 + len(legs))
    exchange = EXCHANGE_TXN_PCT * turnover
    sebi = SEBI_PER_RUPEE * turnover
    ch = ChargeBreakdown(brokerage, STT_SELL_PCT * sell_val, exchange, sebi, STAMP_BUY_PCT * buy_val,
                         GST_PCT * (brokerage + exchange + sebi), 0.0)
    return sell_val - buy_val - ch.total, ch


def target_price_for_net(entry: float, qty: int, lot_size: int, mode: str, amount: float,
                         slippage_per_side: float, tick: float = 0.05, brokerage_per_order: float = 20.0) -> float:
    """Smallest tick-aligned exit premium that yields the configured NET profit.

    per_share mode: ₹amount per option unit (e.g. ₹1 × 65 units = ₹65 per lot).
    total_net mode: ₹amount for the whole trade.
    """
    want = amount * qty if mode == "per_share" else amount
    price = round(entry + tick, 2)
    # jump close to the answer, then walk tick by tick
    est = entry + (want + 2 * brokerage_per_order * 1.2 + entry * qty * 0.002) / qty
    price = max(price, round(round(est / tick) * tick - 20 * tick, 2))
    for _ in range(100_000):
        if net_pnl(entry, price, qty, slippage_per_side, brokerage_per_order)[0] >= want:
            while price - tick > entry and net_pnl(entry, round(price - tick, 2), qty, slippage_per_side,
                                                   brokerage_per_order)[0] >= want:
                price = round(price - tick, 2)
            return round(price, 2)
        price = round(price + tick, 2)
    raise ValueError("target unreachable")
