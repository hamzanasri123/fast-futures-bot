from __future__ import annotations

import asyncio
import csv
import json
import logging
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
import time

from .config import BotConfig
from .models import ClosedTrade, Position, Side

log = logging.getLogger("fast_futures_bot.portfolio")

CSV_HEADERS = [
    "closed_at_utc",
    "symbol",
    "side",
    "entry_price",
    "exit_price",
    "qty",
    "size_usd",
    "gross_pnl_usd",
    "fees_usd",
    "net_pnl_usd",
    "reason",
    "hold_sec",
    "equity_after_usd",
]


class PortfolioManager:
    """Async-safe paper portfolio manager supporting LONG/SHORT 1x futures and continuous cycling."""

    def __init__(self, cfg: BotConfig):
        self.cfg = cfg
        self.lock = asyncio.Lock()

        self.starting_balance_usd = cfg.starting_balance_usd
        self.free_balance_usd = cfg.starting_balance_usd
        self.reserved_margin_usd = 0.0
        self.realized_pnl_usd = 0.0
        self.total_fees_usd = 0.0
        self.peak_equity_usd = cfg.starting_balance_usd
        self.halted = False
        self.halt_reason = ""

        self.active_positions: dict[str, list[Position]] = defaultdict(list)
        self.pending_counts: dict[str, int] = defaultdict(int)
        self.closed_trades: list[ClosedTrade] = []

        self.data_dir = Path(cfg.data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.trades_csv = self.data_dir / "trades.csv"
        self.summary_json = self.data_dir / "summary.json"
        self._init_csv()

    def _init_csv(self) -> None:
        if not self.trades_csv.exists():
            with self.trades_csv.open("w", newline="", encoding="utf-8") as f:
                csv.writer(f).writerow(CSV_HEADERS)

    @property
    def equity_usd(self) -> float:
        return self.free_balance_usd + self.reserved_margin_usd

    @property
    def total_active_positions(self) -> int:
        return sum(len(v) for v in self.active_positions.values())

    @property
    def total_pending_orders(self) -> int:
        return sum(self.pending_counts.values())

    async def request_allocation(self, symbol: str, side: Side) -> float:
        """Reserve margin for a new pending order and return notional size in USD (0 if rejected)."""
        async with self.lock:
            if self.halted:
                return 0.0

            if (self.total_active_positions + self.total_pending_orders) >= self.cfg.max_concurrent_positions:
                return 0.0

            symbol_used = len(self.active_positions[symbol]) + self.pending_counts[symbol]
            if symbol_used >= self.cfg.max_positions_per_symbol:
                return 0.0

            target_margin = self.equity_usd * self.cfg.allocation_pct_per_trade
            margin = min(target_margin, self.free_balance_usd)
            if margin < 10.0:  # Minimum viable margin
                return 0.0

            self.free_balance_usd -= margin
            self.reserved_margin_usd += margin
            self.pending_counts[symbol] += 1
            notional_usd = margin * self.cfg.leverage
            return notional_usd

    async def release_unfilled(self, symbol: str, size_usd: float) -> None:
        """Return reserved margin from a timed-out or canceled pending order."""
        async with self.lock:
            margin = size_usd / self.cfg.leverage
            self.reserved_margin_usd = max(0.0, self.reserved_margin_usd - margin)
            self.free_balance_usd += margin
            self.pending_counts[symbol] = max(0, self.pending_counts[symbol] - 1)

    async def register_position(self, pos: Position) -> None:
        """Convert a filled pending order into an active futures position."""
        async with self.lock:
            pos.entry_fee_usd = pos.size_usd * self.cfg.maker_fee_rate
            self.pending_counts[pos.symbol] = max(0, self.pending_counts[pos.symbol] - 1)
            self.active_positions[pos.symbol].append(pos)

    async def close_position(
        self, pos: Position, exit_price: float, reason: str, now_mono: float | None = None
    ) -> ClosedTrade | None:
        """Close an active position, settle LONG/SHORT PnL + fees, and recycle capital."""
        async with self.lock:
            positions = self.active_positions.get(pos.symbol)
            if not positions or pos not in positions:
                return None

            positions.remove(pos)
            now_m = now_mono if now_mono is not None else time.monotonic()
            hold_sec = max(0.0, now_m - pos.opened_at)

            if pos.side == Side.LONG:
                gross_pnl = (exit_price - pos.entry_price) * pos.qty
            else:
                gross_pnl = (pos.entry_price - exit_price) * pos.qty

            exit_notional = exit_price * pos.qty
            exit_fee_rate = (
                self.cfg.maker_fee_rate if reason == "TP" else self.cfg.taker_fee_rate
            )
            exit_fee = exit_notional * exit_fee_rate
            total_fees = pos.entry_fee_usd + exit_fee
            net_pnl = gross_pnl - total_fees

            margin = pos.size_usd / self.cfg.leverage
            self.reserved_margin_usd = max(0.0, self.reserved_margin_usd - margin)
            self.free_balance_usd += margin + net_pnl
            self.realized_pnl_usd += net_pnl
            self.total_fees_usd += total_fees

            if self.equity_usd > self.peak_equity_usd:
                self.peak_equity_usd = self.equity_usd

            drawdown = (self.peak_equity_usd - self.equity_usd) / max(self.peak_equity_usd, 1e-9)
            if drawdown >= self.cfg.daily_max_drawdown_pct and not self.halted:
                self.halted = True
                self.halt_reason = (
                    f"Max drawdown {drawdown * 100:.2f}% reached limit "
                    f"({self.cfg.daily_max_drawdown_pct * 100:.2f}%)"
                )
                log.error(f"CIRCUIT BREAKER TRIGGERED: {self.halt_reason}")

            trade = ClosedTrade(
                symbol=pos.symbol,
                side=pos.side,
                entry_price=pos.entry_price,
                exit_price=exit_price,
                qty=pos.qty,
                size_usd=pos.size_usd,
                gross_pnl_usd=gross_pnl,
                fees_usd=total_fees,
                net_pnl_usd=net_pnl,
                reason=reason,
                hold_sec=hold_sec,
            )
            self.closed_trades.append(trade)
            self._append_trade_csv(trade)
            self._write_summary_json()

            log.info(
                f"[{pos.symbol}] CLOSE {pos.side.value} ({reason}) | "
                f"Entry={pos.entry_price:.4f} Exit={exit_price:.4f} | "
                f"NetPnL={net_pnl:+.2f} USDT (Fees={total_fees:.2f}) | "
                f"Hold={hold_sec:.1f}s | Equity={self.equity_usd:,.2f} USDT"
            )
            return trade

    def _append_trade_csv(self, t: ClosedTrade) -> None:
        ts_str = datetime.fromtimestamp(t.closed_at, tz=timezone.utc).isoformat()
        with self.trades_csv.open("a", newline="", encoding="utf-8") as f:
            csv.writer(f).writerow(
                [
                    ts_str,
                    t.symbol,
                    t.side.value,
                    f"{t.entry_price:.6f}",
                    f"{t.exit_price:.6f}",
                    f"{t.qty:.8f}",
                    f"{t.size_usd:.2f}",
                    f"{t.gross_pnl_usd:.4f}",
                    f"{t.fees_usd:.4f}",
                    f"{t.net_pnl_usd:.4f}",
                    t.reason,
                    f"{t.hold_sec:.2f}",
                    f"{self.equity_usd:.2f}",
                ]
            )

    def get_stats(self) -> dict:
        n = len(self.closed_trades)
        wins = [t for t in self.closed_trades if t.net_pnl_usd > 0]
        losses = [t for t in self.closed_trades if t.net_pnl_usd <= 0]
        gross_wins = sum(t.net_pnl_usd for t in wins)
        gross_losses = abs(sum(t.net_pnl_usd for t in losses))
        profit_factor = (gross_wins / gross_losses) if gross_losses > 0 else (float("inf") if gross_wins > 0 else 0.0)
        win_rate = (len(wins) / n * 100.0) if n > 0 else 0.0
        return {
            "starting_balance_usd": round(self.starting_balance_usd, 2),
            "equity_usd": round(self.equity_usd, 2),
            "free_balance_usd": round(self.free_balance_usd, 2),
            "reserved_margin_usd": round(self.reserved_margin_usd, 2),
            "realized_pnl_usd": round(self.realized_pnl_usd, 4),
            "total_fees_usd": round(self.total_fees_usd, 4),
            "return_pct": round((self.equity_usd / self.starting_balance_usd - 1.0) * 100.0, 3),
            "closed_trades": n,
            "win_rate_pct": round(win_rate, 2),
            "profit_factor": round(profit_factor, 3) if profit_factor != float("inf") else "inf",
            "active_positions": self.total_active_positions,
            "pending_orders": self.total_pending_orders,
            "halted": self.halted,
            "halt_reason": self.halt_reason,
            "updated_at_utc": datetime.now(timezone.utc).isoformat(),
        }

    def _write_summary_json(self) -> None:
        with self.summary_json.open("w", encoding="utf-8") as f:
            json.dump(self.get_stats(), f, indent=2)
