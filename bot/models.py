from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
import time


class Side(str, Enum):
    LONG = "LONG"
    SHORT = "SHORT"


@dataclass
class PendingOrder:
    symbol: str
    side: Side
    limit_price: float
    size_usd: float
    created_at: float  # time.monotonic()
    obi_at_signal: float = 0.0
    delta_at_signal: float = 0.0


@dataclass
class Position:
    symbol: str
    side: Side
    entry_price: float
    qty: float
    size_usd: float
    tp_price: float
    sl_price: float
    opened_at: float  # time.monotonic()
    opened_wall_ts: float = field(default_factory=time.time)
    entry_fee_usd: float = 0.0
    obi_at_entry: float = 0.0
    delta_at_entry: float = 0.0
    peak_price: float = 0.0
    breakeven_armed: bool = False
    trailing_armed: bool = False

    def __post_init__(self) -> None:
        if self.peak_price <= 0.0:
            self.peak_price = self.entry_price


@dataclass
class ClosedTrade:
    symbol: str
    side: Side
    entry_price: float
    exit_price: float
    qty: float
    size_usd: float
    gross_pnl_usd: float
    fees_usd: float
    net_pnl_usd: float
    reason: str  # "TP", "SL", "TIME", "SHUTDOWN"
    hold_sec: float
    closed_at: float = field(default_factory=time.time)


@dataclass
class SymbolTelemetry:
    symbol: str
    best_bid: float = 0.0
    best_ask: float = 0.0
    obi: float = 0.0
    trade_delta_usd: float = 0.0
    volatility_bps: float = 0.0
    last_tick_proc_ms: float = 0.0
    avg_tick_proc_ms: float = 0.0
    ticks_processed: int = 0
    signals_generated: int = 0
    orders_filled: int = 0
    orders_timed_out: int = 0
