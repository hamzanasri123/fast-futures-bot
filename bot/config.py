from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
import os
import yaml


@dataclass
class BotConfig:
    # Exchange & market
    symbols: list[str] = field(
        default_factory=lambda: ["BTC/USDT:USDT", "ETH/USDT:USDT", "SOL/USDT:USDT"]
    )
    paper_mode: bool = True
    leverage: float = 1.0
    orderbook_limit: int = 10

    # Portfolio & risk
    starting_balance_usd: float = 10_000.0
    allocation_pct_per_trade: float = 0.25
    max_concurrent_positions: int = 3
    max_positions_per_symbol: int = 1
    daily_max_drawdown_pct: float = 0.05

    # Binance USDT-M Futures fees (VIP 0 defaults)
    maker_fee_rate: float = 0.0002
    taker_fee_rate: float = 0.0005

    # Microstructure entry signal
    obi_threshold: float = 0.45
    trade_window_sec: float = 5.0
    min_trade_delta_usd: float = 10_000.0
    min_delta_book_ratio: float = 0.25  # Required 5s delta vs top-5 opposing book USD
    max_spread_pct: float = 0.0005

    # Order lifecycle & trade-after-trade cycling
    order_timeout_sec: float = 15.0
    max_position_hold_sec: float = 180.0
    cooldown_after_fill_sec: float = 1.0
    cooldown_after_close_sec: float = 1.5
    cooldown_after_cancel_sec: float = 1.0

    # Take-profit / Stop-loss (base + dynamic volatility scaling)
    tp_pct: float = 0.0025
    sl_pct: float = 0.0018
    dynamic_volatility_tpsl: bool = True
    volatility_window_sec: float = 60.0
    tp_vol_multiplier: float = 2.5
    sl_vol_multiplier: float = 1.8
    min_tp_pct: float = 0.0015
    max_tp_pct: float = 0.0080
    min_sl_pct: float = 0.0012
    max_sl_pct: float = 0.0060

    # Reporting & persistence
    status_interval_sec: float = 30.0
    data_dir: str = "data"
    log_level: str = "INFO"

    @classmethod
    def from_yaml(cls, path: str | Path) -> "BotConfig":
        p = Path(path)
        raw: dict[str, Any] = {}
        if p.exists():
            with p.open("r", encoding="utf-8") as f:
                raw = yaml.safe_load(f) or {}

        valid_fields = cls.__dataclass_fields__.keys()
        filtered = {k: v for k, v in raw.items() if k in valid_fields}

        # Allow simple env overrides for container deployments
        if os.getenv("BOT_SYMBOLS"):
            filtered["symbols"] = [
                s.strip() for s in os.environ["BOT_SYMBOLS"].split(",") if s.strip()
            ]
        if os.getenv("BOT_STARTING_BALANCE"):
            filtered["starting_balance_usd"] = float(os.environ["BOT_STARTING_BALANCE"])
        if os.getenv("BOT_LOG_LEVEL"):
            filtered["log_level"] = os.environ["BOT_LOG_LEVEL"]
        if os.getenv("BOT_DATA_DIR"):
            filtered["data_dir"] = os.environ["BOT_DATA_DIR"]

        return cls(**filtered)
