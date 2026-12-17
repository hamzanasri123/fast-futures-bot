from __future__ import annotations

import pytest

from bot.config import BotConfig
from bot.engine import FastFuturesBot
from bot.models import Side
from bot.portfolio import PortfolioManager


def make_book(bid: float, ask: float, bid_qty: float, ask_qty: float) -> dict:
    return {
        "bids": [[bid - i * 0.1, bid_qty] for i in range(5)],
        "asks": [[ask + i * 0.1, ask_qty] for i in range(5)],
    }


@pytest.mark.asyncio
async def test_o1_trade_delta_and_prune_on_read(tmp_path):
    cfg = BotConfig(
        symbols=["BTC/USDT:USDT"],
        data_dir=str(tmp_path),
        trade_window_sec=5.0,
        use_trend_filter=False,
        use_anti_chase=False,
    )
    mgr = PortfolioManager(cfg)
    bot = FastFuturesBot("BTC/USDT:USDT", None, mgr, cfg)

    bot.process_trades_batch(
        [
            {"price": 100.0, "amount": 200.0, "side": "buy"},   # +20,000
            {"price": 100.0, "amount": 50.0, "side": "sell"},   # -5,000
        ],
        now=10.0,
    )
    assert bot.trade_delta_usd == pytest.approx(15_000.0)

    # After 6 seconds with NO new trades, orderbook tick must prune stale delta to 0
    await bot.process_orderbook_tick(make_book(100.0, 100.02, 100.0, 100.0), now=16.5)
    assert bot.trade_delta_usd == pytest.approx(0.0)
    assert bot.pending_order is None


@pytest.mark.asyncio
async def test_trade_after_trade_long_tp_then_short_tp(tmp_path):
    cfg = BotConfig(
        symbols=["ETH/USDT:USDT"],
        data_dir=str(tmp_path),
        starting_balance_usd=10_000.0,
        allocation_pct_per_trade=0.25,
        obi_threshold=0.45,
        min_trade_delta_usd=5_000.0,
        min_trade_delta_by_symbol={},
        min_delta_book_ratio=0.1,
        tp_pct=0.0045,
        sl_pct=0.0025,
        dynamic_volatility_tpsl=False,
        use_trend_filter=False,
        use_anti_chase=False,
        use_breakeven_trailing=False,
        cooldown_after_fill_sec=0.5,
        cooldown_after_close_sec=1.0,
    )
    mgr = PortfolioManager(cfg)
    bot = FastFuturesBot("ETH/USDT:USDT", None, mgr, cfg)

    # --- TRADE 1: LONG ---
    bot.process_trades_batch([{"price": 2000.0, "amount": 10.0, "side": "buy"}], now=100.0)
    await bot.process_orderbook_tick(make_book(2000.0, 2000.2, 50.0, 5.0), now=100.1)
    assert bot.pending_order is not None
    assert bot.pending_order.side == Side.LONG
    assert bot.pending_order.limit_price == 2000.0
    assert mgr.reserved_margin_usd == pytest.approx(2500.0)

    # Ask drops to our bid -> FILL
    await bot.process_orderbook_tick(make_book(1999.8, 2000.0, 20.0, 20.0), now=101.0)
    assert bot.pending_order is None
    assert len(mgr.active_positions["ETH/USDT:USDT"]) == 1

    # Price rallies to TP (2000 * 1.0045 = 2009.0) -> CLOSE TP
    await bot.process_orderbook_tick(make_book(2009.5, 2009.7, 20.0, 20.0), now=105.0)
    assert len(mgr.active_positions["ETH/USDT:USDT"]) == 0
    assert len(mgr.closed_trades) == 1
    assert mgr.closed_trades[0].side == Side.LONG
    assert mgr.closed_trades[0].reason == "TP"
    assert mgr.closed_trades[0].net_pnl_usd > 0.0
    assert mgr.reserved_margin_usd == pytest.approx(0.0)
    equity_after_long = mgr.equity_usd
    assert equity_after_long > 10_000.0

    # --- TRADE 2: SHORT immediately after cooldown ---
    bot.process_trades_batch([{"price": 2009.0, "amount": 15.0, "side": "sell"}], now=106.5)
    await bot.process_orderbook_tick(make_book(2009.0, 2009.2, 5.0, 50.0), now=106.6)
    assert bot.pending_order is not None
    assert bot.pending_order.side == Side.SHORT
    assert bot.pending_order.limit_price == 2009.2

    # Bid lifts to our ask -> SHORT FILL
    await bot.process_orderbook_tick(make_book(2009.2, 2009.4, 20.0, 20.0), now=107.0)
    assert bot.pending_order is None
    assert len(mgr.active_positions["ETH/USDT:USDT"]) == 1
    assert mgr.active_positions["ETH/USDT:USDT"][0].side == Side.SHORT

    # Price drops to SHORT TP -> CLOSE TP
    await bot.process_orderbook_tick(make_book(1999.0, 1999.5, 20.0, 20.0), now=112.0)
    assert len(mgr.active_positions["ETH/USDT:USDT"]) == 0
    assert len(mgr.closed_trades) == 2
    assert mgr.closed_trades[1].side == Side.SHORT
    assert mgr.closed_trades[1].reason == "TP"
    assert mgr.closed_trades[1].net_pnl_usd > 0.0
    assert mgr.equity_usd > equity_after_long
    assert (tmp_path / "trades.csv").exists()
    assert (tmp_path / "summary.json").exists()


@pytest.mark.asyncio
async def test_unfilled_order_timeout_releases_margin(tmp_path):
    cfg = BotConfig(
        symbols=["SOL/USDT:USDT"],
        data_dir=str(tmp_path),
        order_timeout_sec=15.0,
        obi_threshold=0.45,
        min_trade_delta_usd=5_000.0,
        min_trade_delta_by_symbol={},
        min_delta_book_ratio=0.1,
        use_trend_filter=False,
        use_anti_chase=False,
    )
    mgr = PortfolioManager(cfg)
    bot = FastFuturesBot("SOL/USDT:USDT", None, mgr, cfg)

    bot.process_trades_batch([{"price": 150.0, "amount": 100.0, "side": "buy"}], now=10.0)
    await bot.process_orderbook_tick(make_book(150.0, 150.02, 500.0, 20.0), now=10.0)
    assert bot.pending_order is not None
    assert mgr.reserved_margin_usd > 0.0

    # Price runs away, never fills -> timeout at 25.5s
    await bot.process_orderbook_tick(make_book(151.0, 151.02, 100.0, 100.0), now=25.5)
    assert bot.pending_order is None
    assert mgr.reserved_margin_usd == pytest.approx(0.0)
    assert mgr.free_balance_usd == pytest.approx(cfg.starting_balance_usd)
    assert bot.telemetry.orders_timed_out == 1


@pytest.mark.asyncio
async def test_time_stop_and_circuit_breaker(tmp_path):
    cfg = BotConfig(
        symbols=["BTC/USDT:USDT"],
        data_dir=str(tmp_path),
        starting_balance_usd=1000.0,
        allocation_pct_per_trade=1.0,
        daily_max_drawdown_pct=0.02,
        max_position_hold_sec=30.0,
        obi_threshold=0.45,
        min_trade_delta_usd=1_000.0,
        min_trade_delta_by_symbol={},
        min_delta_book_ratio=0.01,
        dynamic_volatility_tpsl=False,
        use_trend_filter=False,
        use_anti_chase=False,
        use_breakeven_trailing=False,
        sl_pct=0.05,
        tp_pct=0.05,
    )
    mgr = PortfolioManager(cfg)
    bot = FastFuturesBot("BTC/USDT:USDT", None, mgr, cfg)

    bot.process_trades_batch([{"price": 100.0, "amount": 50.0, "side": "buy"}], now=1.0)
    await bot.process_orderbook_tick(make_book(100.0, 100.01, 100.0, 5.0), now=1.0)
    await bot.process_orderbook_tick(make_book(99.99, 100.0, 50.0, 50.0), now=2.0)
    assert len(mgr.active_positions["BTC/USDT:USDT"]) == 1

    # After 35s, price dropped 3% (triggers TIME exit and >2% drawdown circuit breaker)
    await bot.process_orderbook_tick(make_book(97.0, 97.02, 50.0, 50.0), now=35.0)
    assert len(mgr.closed_trades) == 1
    assert mgr.closed_trades[0].reason == "TIME"
    assert mgr.halted is True
    assert await mgr.request_allocation("BTC/USDT:USDT", Side.LONG) == 0.0


@pytest.mark.asyncio
async def test_anti_chase_blocks_blowoff_spike(tmp_path):
    cfg = BotConfig(
        symbols=["ETH/USDT:USDT"],
        data_dir=str(tmp_path),
        obi_threshold=0.50,
        min_trade_delta_usd=10_000.0,
        min_trade_delta_by_symbol={},
        min_delta_book_ratio=0.05,
        use_trend_filter=False,
        use_anti_chase=True,
        anti_chase_window_sec=15.0,
        max_recent_move_pct=0.0012,  # 12 bps
    )
    mgr = PortfolioManager(cfg)
    bot = FastFuturesBot("ETH/USDT:USDT", None, mgr, cfg)

    # Seed baseline price at 1000.0
    await bot.process_orderbook_tick(make_book(1000.0, 1000.1, 20.0, 20.0), now=10.0)
    # 3s later, price spikes +25 bps to 1002.5 with huge buy delta and OBI
    bot.process_trades_batch([{"price": 1002.5, "amount": 100.0, "side": "buy"}], now=13.0)
    await bot.process_orderbook_tick(make_book(1002.5, 1002.6, 100.0, 5.0), now=13.0)

    # Anti-chase must block buying the top of the +25bps spike
    assert bot.pending_order is None


@pytest.mark.asyncio
async def test_trend_filter_blocks_counter_trend(tmp_path):
    cfg = BotConfig(
        symbols=["BTC/USDT:USDT"],
        data_dir=str(tmp_path),
        obi_threshold=0.50,
        min_trade_delta_usd=10_000.0,
        min_trade_delta_by_symbol={},
        min_delta_book_ratio=0.05,
        use_trend_filter=True,
        ema_fast_period=5,
        ema_slow_period=20,
        trend_warmup_samples=10,
        use_anti_chase=False,
    )
    mgr = PortfolioManager(cfg)
    bot = FastFuturesBot("BTC/USDT:USDT", None, mgr, cfg)

    # Feed 15 seconds of steady uptrend so ema_fast > ema_slow
    for i in range(15):
        px = 1000.0 + i * 0.5
        await bot.process_orderbook_tick(make_book(px, px + 0.1, 20.0, 20.0), now=float(i + 1))

    assert bot.ema_fast > bot.ema_slow

    # Try to trigger a counter-trend SHORT -> must be blocked
    bot.process_trades_batch([{"price": 1007.0, "amount": 100.0, "side": "sell"}], now=16.0)
    await bot.process_orderbook_tick(make_book(1007.0, 1007.1, 5.0, 100.0), now=16.0)
    assert bot.pending_order is None

    # Now trigger an aligned LONG -> must be allowed
    bot.process_trades_batch([{"price": 1007.0, "amount": 300.0, "side": "buy"}], now=17.0)
    await bot.process_orderbook_tick(make_book(1007.0, 1007.1, 100.0, 5.0), now=17.0)
    assert bot.pending_order is not None
    assert bot.pending_order.side == Side.LONG


@pytest.mark.asyncio
async def test_breakeven_and_trailing_stop_locks_profit(tmp_path):
    cfg = BotConfig(
        symbols=["ETH/USDT:USDT"],
        data_dir=str(tmp_path),
        obi_threshold=0.50,
        min_trade_delta_usd=5_000.0,
        min_trade_delta_by_symbol={},
        min_delta_book_ratio=0.05,
        tp_pct=0.0050,
        sl_pct=0.0025,
        dynamic_volatility_tpsl=False,
        use_trend_filter=False,
        use_anti_chase=False,
        use_breakeven_trailing=True,
        breakeven_trigger_pct=0.0020,
        breakeven_lock_pct=0.0008,
        trailing_activate_pct=0.0028,
        trailing_distance_pct=0.0014,
    )
    mgr = PortfolioManager(cfg)
    bot = FastFuturesBot("ETH/USDT:USDT", None, mgr, cfg)

    # Enter and fill LONG @ 1000.0
    bot.process_trades_batch([{"price": 1000.0, "amount": 20.0, "side": "buy"}], now=1.0)
    await bot.process_orderbook_tick(make_book(1000.0, 1000.1, 100.0, 5.0), now=1.0)
    await bot.process_orderbook_tick(make_book(999.9, 1000.0, 20.0, 20.0), now=2.0)
    pos = mgr.active_positions["ETH/USDT:USDT"][0]

    # Rally +35 bps to 1003.5 -> arms breakeven and trailing stop (~1002.095)
    await bot.process_orderbook_tick(make_book(1003.5, 1003.6, 20.0, 20.0), now=10.0)
    assert pos.breakeven_armed is True
    assert pos.trailing_armed is True
    assert pos.sl_price > 1002.0

    # Pullback to 1002.0 -> closes on TRAIL with positive net PnL after fees
    await bot.process_orderbook_tick(make_book(1002.0, 1002.1, 20.0, 20.0), now=15.0)
    assert len(mgr.closed_trades) == 1
    assert mgr.closed_trades[0].reason == "TRAIL"
    assert mgr.closed_trades[0].net_pnl_usd > 0.0
