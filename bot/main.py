from __future__ import annotations

import argparse
import asyncio
import logging
import signal
import sys
from pathlib import Path

import ccxt.pro as ccxtpro

from .config import BotConfig
from .engine import FastFuturesBot
from .portfolio import PortfolioManager


def setup_logging(level: str) -> None:
    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
        format="%(asctime)s.%(msecs)03d | %(levelname)-5s | %(name)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        stream=sys.stdout,
    )


async def status_reporter(
    manager: PortfolioManager,
    bots: list[FastFuturesBot],
    interval_sec: float,
    stop_event: asyncio.Event,
) -> None:
    log = logging.getLogger("fast_futures_bot.status")
    while not stop_event.is_set():
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=interval_sec)
            break
        except asyncio.TimeoutError:
            pass

        stats = manager.get_stats()
        sym_parts = []
        for b in bots:
            t = b.telemetry
            short_sym = b.symbol.split("/")[0]
            sym_parts.append(
                f"{short_sym}[bid={t.best_bid:.2f} OBI={t.obi:+.2f} "
                f"5sΔ=${t.trade_delta_usd:+,.0f} vol={t.volatility_bps:.1f}bps "
                f"proc={t.avg_tick_proc_ms:.2f}ms]"
            )
        log.info(
            f"EQUITY=${stats['equity_usd']:,.2f} ({stats['return_pct']:+.2f}%) | "
            f"Realized=${stats['realized_pnl_usd']:+.2f} | Trades={stats['closed_trades']} "
            f"(WR={stats['win_rate_pct']:.1f}% PF={stats['profit_factor']}) | "
            f"Open={stats['active_positions']} Pending={stats['pending_orders']} | "
            + " ".join(sym_parts)
        )


async def run_bot(config_path: str, duration_sec: float | None = None) -> None:
    cfg = BotConfig.from_yaml(config_path)
    setup_logging(cfg.log_level)
    log = logging.getLogger("fast_futures_bot.main")

    log.info(
        f"Starting FastFuturesBot | Mode={'PAPER' if cfg.paper_mode else 'LIVE'} | "
        f"Market=Binance USDT-M Perpetuals ({cfg.leverage:.1f}x) | "
        f"Symbols={cfg.symbols} | Balance=${cfg.starting_balance_usd:,.2f}"
    )

    exchange = ccxtpro.binanceusdm(
        {
            "enableRateLimit": True,
            "newUpdates": True,
            "options": {"defaultType": "swap"},
        }
    )

    manager = PortfolioManager(cfg)
    bots = [FastFuturesBot(sym, exchange, manager, cfg) for sym in cfg.symbols]
    stop_event = asyncio.Event()

    loop = asyncio.get_running_loop()

    def _request_shutdown() -> None:
        if not stop_event.is_set():
            log.info("Shutdown signal received — closing gracefully...")
            stop_event.set()
            for b in bots:
                b.stop()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, _request_shutdown)
        except NotImplementedError:
            pass

    tasks = [asyncio.create_task(b.run(), name=f"bot:{b.symbol}") for b in bots]
    tasks.append(
        asyncio.create_task(
            status_reporter(manager, bots, cfg.status_interval_sec, stop_event),
            name="status_reporter",
        )
    )

    try:
        if duration_sec is not None:
            await asyncio.sleep(duration_sec)
            _request_shutdown()
        else:
            await stop_event.wait()
    finally:
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

        for b in bots:
            await b.cleanup()

        await exchange.close()
        final_stats = manager.get_stats()
        log.info(f"Final Portfolio Summary: {final_stats}")


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Fast event-driven Binance USDT-M Perpetual Futures Paper Bot"
    )
    parser.add_argument(
        "-c",
        "--config",
        default=str(Path("config.yaml")),
        help="Path to YAML configuration file (default: config.yaml)",
    )
    parser.add_argument(
        "--duration",
        type=float,
        default=None,
        help="Optional run duration in seconds (useful for smoke tests)",
    )
    args = parser.parse_args()

    # Enable uvloop on Linux/macOS if available for faster asyncio dispatch
    try:
        import uvloop

        uvloop.install()
    except ImportError:
        pass

    asyncio.run(run_bot(args.config, duration_sec=args.duration))


if __name__ == "__main__":
    main()
