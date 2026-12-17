from __future__ import annotations

import asyncio
from collections import deque
import logging
import math
import time
from typing import Any

from .config import BotConfig
from .models import PendingOrder, Position, Side, SymbolTelemetry
from .portfolio import PortfolioManager

log = logging.getLogger("fast_futures_bot.engine")

OBI_WEIGHTS = (1.0, 0.7, 0.5, 0.3, 0.2)


class FastFuturesBot:
    """Event-driven microstructure paper bot for a single USDT-M perpetual symbol (LONG & SHORT)."""

    def __init__(
        self,
        symbol: str,
        exchange: Any,
        manager: PortfolioManager,
        cfg: BotConfig,
    ):
        self.symbol = symbol
        self.exchange = exchange
        self.manager = manager
        self.cfg = cfg

        self.pending_order: PendingOrder | None = None
        self.telemetry = SymbolTelemetry(symbol=symbol)

        # O(1) rolling trade delta state
        self.recent_trades: deque[tuple[float, float]] = deque()
        self.trade_delta_usd: float = 0.0

        # Rolling 60s mid-price samples for dynamic volatility TP/SL
        self._mid_samples: deque[tuple[float, float]] = deque()
        self._last_mid_sample_ts: float = 0.0

        # Short-term EMA trend state (sampled once per second in O(1))
        self.ema_fast: float = 0.0
        self.ema_slow: float = 0.0
        self._ema_samples: int = 0
        self._last_ema_ts: float = 0.0
        self._alpha_fast = 2.0 / (max(cfg.ema_fast_period, 2) + 1.0)
        self._alpha_slow = 2.0 / (max(cfg.ema_slow_period, 3) + 1.0)

        # Anti-chase rolling mid-price window (sampled every 0.5s)
        self._chase_samples: deque[tuple[float, float]] = deque()
        self._last_chase_ts: float = 0.0

        self.cooldown_until: float = 0.0
        self._stop_event = asyncio.Event()

    def stop(self) -> None:
        self._stop_event.set()

    def _prune_trades(self, now: float) -> None:
        cutoff = now - self.cfg.trade_window_sec
        trades = self.recent_trades
        while trades and trades[0][0] < cutoff:
            _, old_vol = trades.popleft()
            self.trade_delta_usd -= old_vol

    def _update_trend(self, mid: float, now: float) -> None:
        """Update O(1) 1-second fast/slow EMAs on mid-price."""
        if self._ema_samples == 0:
            self.ema_fast = mid
            self.ema_slow = mid
            self._ema_samples = 1
            self._last_ema_ts = now
            return

        if (now - self._last_ema_ts) >= 1.0:
            self.ema_fast += self._alpha_fast * (mid - self.ema_fast)
            self.ema_slow += self._alpha_slow * (mid - self.ema_slow)
            self._ema_samples += 1
            self._last_ema_ts = now

    def _trend_allows(self, side: Side, mid: float) -> bool:
        """Allow LONG only in short-term uptrend and SHORT only in short-term downtrend."""
        if not self.cfg.use_trend_filter:
            return True
        if self._ema_samples < self.cfg.trend_warmup_samples:
            return False
        if side == Side.LONG:
            return self.ema_fast >= self.ema_slow and mid >= self.ema_slow
        return self.ema_fast <= self.ema_slow and mid <= self.ema_slow

    def _update_anti_chase(self, mid: float, now: float) -> float:
        """Return recent percentage move over anti_chase_window_sec."""
        if (now - self._last_chase_ts) >= 0.5 or not self._chase_samples:
            self._chase_samples.append((now, mid))
            self._last_chase_ts = now

        cutoff = now - self.cfg.anti_chase_window_sec
        while len(self._chase_samples) > 1 and self._chase_samples[0][0] < cutoff:
            self._chase_samples.popleft()

        oldest_mid = self._chase_samples[0][1]
        if oldest_mid <= 0.0:
            return 0.0
        return (mid - oldest_mid) / oldest_mid

    def _update_volatility(self, mid: float, now: float) -> float:
        """Track rolling mid-price return std-dev (decimal volatility, e.g. 0.001 = 10 bps)."""
        if now - self._last_mid_sample_ts >= 0.5:
            self._mid_samples.append((now, mid))
            self._last_mid_sample_ts = now

        cutoff = now - self.cfg.volatility_window_sec
        while self._mid_samples and self._mid_samples[0][0] < cutoff:
            self._mid_samples.popleft()

        n = len(self._mid_samples)
        if n < 5:
            return 0.0

        returns = []
        prev_p = self._mid_samples[0][1]
        for _, p in list(self._mid_samples)[1:]:
            if prev_p > 0:
                returns.append((p - prev_p) / prev_p)
            prev_p = p

        if len(returns) < 2:
            return 0.0

        mean = sum(returns) / len(returns)
        var = sum((r - mean) ** 2 for r in returns) / len(returns)
        vol = math.sqrt(var) * math.sqrt(60.0)
        self.telemetry.volatility_bps = vol * 10_000.0
        return vol

    def _compute_tp_sl_pct(self, vol: float) -> tuple[float, float]:
        if not self.cfg.dynamic_volatility_tpsl or vol <= 0.0:
            return self.cfg.tp_pct, self.cfg.sl_pct

        tp = min(max(vol * self.cfg.tp_vol_multiplier, self.cfg.min_tp_pct), self.cfg.max_tp_pct)
        sl = min(max(vol * self.cfg.sl_vol_multiplier, self.cfg.min_sl_pct), self.cfg.max_sl_pct)
        return tp, sl

    def _update_breakeven_and_trailing(
        self, pos: Position, mark_price: float
    ) -> None:
        """Advance SL to breakeven (+fees) and then trail behind peak price."""
        if not self.cfg.use_breakeven_trailing:
            return

        if pos.side == Side.LONG:
            if mark_price > pos.peak_price:
                pos.peak_price = mark_price
            gain_pct = (pos.peak_price - pos.entry_price) / pos.entry_price

            if not pos.breakeven_armed and gain_pct >= self.cfg.breakeven_trigger_pct:
                be_sl = pos.entry_price * (1.0 + self.cfg.breakeven_lock_pct)
                if be_sl > pos.sl_price:
                    pos.sl_price = be_sl
                    pos.breakeven_armed = True
                    log.info(
                        f"[{self.symbol}] BREAKEVEN ARMED LONG | "
                        f"NewSL={pos.sl_price:.4f} (Entry={pos.entry_price:.4f})"
                    )

            if gain_pct >= self.cfg.trailing_activate_pct:
                trail_sl = pos.peak_price * (1.0 - self.cfg.trailing_distance_pct)
                if trail_sl > pos.sl_price:
                    pos.sl_price = trail_sl
                    pos.trailing_armed = True
        else:
            if mark_price < pos.peak_price:
                pos.peak_price = mark_price
            gain_pct = (pos.entry_price - pos.peak_price) / pos.entry_price

            if not pos.breakeven_armed and gain_pct >= self.cfg.breakeven_trigger_pct:
                be_sl = pos.entry_price * (1.0 - self.cfg.breakeven_lock_pct)
                if be_sl < pos.sl_price:
                    pos.sl_price = be_sl
                    pos.breakeven_armed = True
                    log.info(
                        f"[{self.symbol}] BREAKEVEN ARMED SHORT | "
                        f"NewSL={pos.sl_price:.4f} (Entry={pos.entry_price:.4f})"
                    )

            if gain_pct >= self.cfg.trailing_activate_pct:
                trail_sl = pos.peak_price * (1.0 + self.cfg.trailing_distance_pct)
                if trail_sl < pos.sl_price:
                    pos.sl_price = trail_sl
                    pos.trailing_armed = True

    def process_trades_batch(self, trades: list[dict[str, Any]], now: float | None = None) -> None:
        """Ingest a batch of live trades in O(k) and update the O(1) rolling trade delta."""
        ts = now if now is not None else time.monotonic()
        for t in trades:
            price = t.get("price")
            amount = t.get("amount")
            side = t.get("side")
            if not price or not amount or side not in ("buy", "sell"):
                continue
            usd_vol = float(price) * float(amount)
            signed_vol = usd_vol if side == "buy" else -usd_vol
            self.recent_trades.append((ts, signed_vol))
            self.trade_delta_usd += signed_vol

        self._prune_trades(ts)
        self.telemetry.trade_delta_usd = self.trade_delta_usd

    async def process_orderbook_tick(
        self, ob: dict[str, Any], now: float | None = None
    ) -> None:
        """React to a single order book snapshot/delta in sub-millisecond time."""
        t0 = time.perf_counter()
        bids = ob.get("bids")
        asks = ob.get("asks")
        if not bids or not asks:
            return

        best_bid = float(bids[0][0])
        best_ask = float(asks[0][0])
        if best_bid <= 0.0 or best_ask <= 0.0 or best_ask < best_bid:
            return

        ts = now if now is not None else time.monotonic()
        self.telemetry.best_bid = best_bid
        self.telemetry.best_ask = best_ask

        mid = 0.5 * (best_bid + best_ask)
        vol = self._update_volatility(mid, ts)
        self._update_trend(mid, ts)
        recent_move = self._update_anti_chase(mid, ts)

        # 1. Check active positions for breakeven/trailing + instant TP / SL / Time-stop exit
        positions = self.manager.active_positions.get(self.symbol)
        if positions:
            for pos in list(positions):
                hold_sec = ts - pos.opened_at
                if pos.side == Side.LONG:
                    self._update_breakeven_and_trailing(pos, best_bid)
                    if best_bid <= pos.sl_price:
                        reason = "TRAIL" if pos.trailing_armed else ("BE" if pos.breakeven_armed else "SL")
                        await self.manager.close_position(pos, best_bid, reason, now_mono=ts)
                        self.cooldown_until = ts + self.cfg.cooldown_after_close_sec
                    elif best_bid >= pos.tp_price:
                        await self.manager.close_position(pos, pos.tp_price, "TP", now_mono=ts)
                        self.cooldown_until = ts + self.cfg.cooldown_after_close_sec
                    elif hold_sec >= self.cfg.max_position_hold_sec:
                        await self.manager.close_position(pos, best_bid, "TIME", now_mono=ts)
                        self.cooldown_until = ts + self.cfg.cooldown_after_close_sec
                else:  # SHORT
                    self._update_breakeven_and_trailing(pos, best_ask)
                    if best_ask >= pos.sl_price:
                        reason = "TRAIL" if pos.trailing_armed else ("BE" if pos.breakeven_armed else "SL")
                        await self.manager.close_position(pos, best_ask, reason, now_mono=ts)
                        self.cooldown_until = ts + self.cfg.cooldown_after_close_sec
                    elif best_ask <= pos.tp_price:
                        await self.manager.close_position(pos, pos.tp_price, "TP", now_mono=ts)
                        self.cooldown_until = ts + self.cfg.cooldown_after_close_sec
                    elif hold_sec >= self.cfg.max_position_hold_sec:
                        await self.manager.close_position(pos, best_ask, "TIME", now_mono=ts)
                        self.cooldown_until = ts + self.cfg.cooldown_after_close_sec

        # 2. Check pending maker limit order fill or timeout
        if self.pending_order is not None:
            po = self.pending_order
            filled = (
                (po.side == Side.LONG and best_ask <= po.limit_price)
                or (po.side == Side.SHORT and best_bid >= po.limit_price)
            )
            if filled:
                entry = po.limit_price
                tp_pct, sl_pct = self._compute_tp_sl_pct(vol)
                if po.side == Side.LONG:
                    tp_price = entry * (1.0 + tp_pct)
                    sl_price = entry * (1.0 - sl_pct)
                else:
                    tp_price = entry * (1.0 - tp_pct)
                    sl_price = entry * (1.0 + sl_pct)

                pos = Position(
                    symbol=self.symbol,
                    side=po.side,
                    entry_price=entry,
                    qty=po.size_usd / entry,
                    size_usd=po.size_usd,
                    tp_price=tp_price,
                    sl_price=sl_price,
                    opened_at=ts,
                    obi_at_entry=po.obi_at_signal,
                    delta_at_entry=po.delta_at_signal,
                )
                await self.manager.register_position(pos)
                self.pending_order = None
                self.telemetry.orders_filled += 1
                self.cooldown_until = ts + self.cfg.cooldown_after_fill_sec
                log.info(
                    f"[{self.symbol}] FILL {pos.side.value} @ {entry:.4f} | "
                    f"Size=${pos.size_usd:,.0f} | TP={tp_price:.4f} ({tp_pct*100:.2f}%) | "
                    f"SL={sl_price:.4f} ({sl_pct*100:.2f}%) | OBI={po.obi_at_signal:+.2f}"
                )
            elif (ts - po.created_at) >= self.cfg.order_timeout_sec:
                await self.manager.release_unfilled(self.symbol, po.size_usd)
                self.pending_order = None
                self.telemetry.orders_timed_out += 1
                self.cooldown_until = ts + self.cfg.cooldown_after_cancel_sec
                log.debug(f"[{self.symbol}] CANCELED unfilled {po.side.value} limit @ {po.limit_price:.4f}")

            self._record_latency(t0)
            return

        # 3. Distance-weighted Order Book Imbalance (top 5 levels)
        bid_w_vol = sum(float(b[1]) * w for b, w in zip(bids, OBI_WEIGHTS))
        ask_w_vol = sum(float(a[1]) * w for a, w in zip(asks, OBI_WEIGHTS))
        obi = (bid_w_vol - ask_w_vol) / (bid_w_vol + ask_w_vol + 1e-9)
        self.telemetry.obi = obi

        # 4. O(1) prune-on-read 5s aggressive trade delta
        self._prune_trades(ts)
        delta_usd = self.trade_delta_usd
        self.telemetry.trade_delta_usd = delta_usd

        # 5. Skip entry scan if on cooldown or already holding max positions for this symbol
        if ts < self.cooldown_until or self.manager.halted:
            self._record_latency(t0)
            return
        if len(self.manager.active_positions.get(self.symbol, ())) >= self.cfg.max_positions_per_symbol:
            self._record_latency(t0)
            return

        # 6. Symmetric LONG & SHORT microstructure entry trigger + trend & anti-chase filters
        spread_pct = (best_ask - best_bid) / best_bid
        if spread_pct < self.cfg.max_spread_pct:
            ask_top5_usd = sum(float(a[0]) * float(a[1]) for a in asks[:5])
            bid_top5_usd = sum(float(b[0]) * float(b[1]) for b in bids[:5])
            min_sym_delta = self.cfg.min_delta_for_symbol(self.symbol)

            long_delta_req = max(min_sym_delta, ask_top5_usd * self.cfg.min_delta_book_ratio)
            short_delta_req = max(min_sym_delta, bid_top5_usd * self.cfg.min_delta_book_ratio)

            signal_side: Side | None = None
            limit_price = 0.0
            if obi > self.cfg.obi_threshold and delta_usd > long_delta_req:
                chase_ok = (not self.cfg.use_anti_chase) or (recent_move <= self.cfg.max_recent_move_pct)
                if chase_ok and self._trend_allows(Side.LONG, mid):
                    signal_side = Side.LONG
                    limit_price = best_bid
            elif obi < -self.cfg.obi_threshold and delta_usd < -short_delta_req:
                chase_ok = (not self.cfg.use_anti_chase) or (recent_move >= -self.cfg.max_recent_move_pct)
                if chase_ok and self._trend_allows(Side.SHORT, mid):
                    signal_side = Side.SHORT
                    limit_price = best_ask

            if signal_side is not None:
                size_usd = await self.manager.request_allocation(self.symbol, signal_side)
                if size_usd > 0.0:
                    self.pending_order = PendingOrder(
                        symbol=self.symbol,
                        side=signal_side,
                        limit_price=limit_price,
                        size_usd=size_usd,
                        created_at=ts,
                        obi_at_signal=obi,
                        delta_at_signal=delta_usd,
                    )
                    self.telemetry.signals_generated += 1
                    log.info(
                        f"[{self.symbol}] SIGNAL {signal_side.value} | "
                        f"OBI={obi:+.2f} | 5sDelta=${delta_usd:+,.0f} | "
                        f"15sMove={recent_move*10000:+.1f}bps | "
                        f"Spread={spread_pct*10000:.1f}bps -> Limit @ {limit_price:.4f}"
                    )

        self._record_latency(t0)

    def _record_latency(self, t0: float) -> None:
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        tel = self.telemetry
        tel.last_tick_proc_ms = elapsed_ms
        tel.ticks_processed += 1
        if tel.ticks_processed == 1:
            tel.avg_tick_proc_ms = elapsed_ms
        else:
            tel.avg_tick_proc_ms = 0.95 * tel.avg_tick_proc_ms + 0.05 * elapsed_ms

    async def stream_trades(self) -> None:
        while not self._stop_event.is_set():
            try:
                trades = await self.exchange.watch_trades(self.symbol)
                self.process_trades_batch(trades)
            except asyncio.CancelledError:
                break
            except Exception as e:
                log.warning(f"[{self.symbol}] trade stream error: {e}")
                self.recent_trades.clear()
                self.trade_delta_usd = 0.0
                await asyncio.sleep(1.0)

    async def stream_orderbook(self) -> None:
        while not self._stop_event.is_set():
            try:
                ob = await self.exchange.watch_order_book(
                    self.symbol, limit=self.cfg.orderbook_limit
                )
                await self.process_orderbook_tick(ob)
            except asyncio.CancelledError:
                break
            except Exception as e:
                log.warning(f"[{self.symbol}] orderbook stream error: {e}")
                await asyncio.sleep(1.0)

    async def cleanup(self) -> None:
        """Release any pending order and close open positions on graceful shutdown."""
        if self.pending_order is not None:
            await self.manager.release_unfilled(self.symbol, self.pending_order.size_usd)
            self.pending_order = None

        positions = list(self.manager.active_positions.get(self.symbol, ()))
        for pos in positions:
            exit_px = self.telemetry.best_bid if pos.side == Side.LONG else self.telemetry.best_ask
            if exit_px <= 0.0:
                exit_px = pos.entry_price
            await self.manager.close_position(pos, exit_px, "SHUTDOWN")

    async def run(self) -> None:
        await asyncio.gather(self.stream_trades(), self.stream_orderbook())
