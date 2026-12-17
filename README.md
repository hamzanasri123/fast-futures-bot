# Fast Binance USDT-M Perpetual Futures Bot (Paper Engine)

Event-driven, sub-millisecond market microstructure trading engine for **Binance USDT-M Perpetual Futures** (**LONG & SHORT**, 1x leverage) designed to cycle **trade-after-trade** continuously using live WebSocket order book and trade tape streams.

## Key Features

- **Real-Time Microstructure Signals (No Lagging Candles)**
  - **Distance-Weighted Order Book Imbalance (OBI)** across top 5 levels (`1.0, 0.7, 0.5, 0.3, 0.2`) to resist level 4–5 spoofing.
  - **O(1) Rolling 5-Second Aggressive Trade Delta** with prune-on-read (eliminates per-tick O(N) loops and stale-delta bugs).
  - **Symmetric LONG & SHORT Entries** with dynamic liquidity-scaled thresholds so BTC, ETH, and SOL all trigger cleanly.
- **Continuous Trade-After-Trade Cycling**
  - Instant TP/SL checks on every order book tick.
  - Maker limit entries (`best_bid` for LONG, `best_ask` for SHORT) with fast 15s unfilled timeout.
  - Time-stop exit (`max_position_hold_sec`) so stagnant trades don't lock up capital.
  - Realized PnL + margin is immediately recycled into `free_balance_usd` for the next trade.
- **Risk & Telemetry**
  - Dynamic 60-second volatility-adjusted TP/SL.
  - Realistic Binance USDT-M Futures maker/taker fee accounting.
  - Daily max-drawdown circuit breaker.
  - Persistent trade journal (`data/trades.csv`) and live JSON summary (`data/summary.json`).
  - Automatic `uvloop` acceleration on Linux/macOS + per-tick latency telemetry.

## Quick Start (Local)

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

# Run the paper trading bot against live Binance USDT-M WebSockets
python -m bot.main --config config.yaml
```

## Deploy on a Cloud VPS (Docker — Recommended)

For lowest latency to Binance Futures, deploy on a VPS in **AWS Tokyo (`ap-northeast-1`)** or **Singapore (`ap-southeast-1`)**:

```bash
git clone <your-repo-url>
cd fast-futures-bot
docker compose up -d --build
docker compose logs -f
```

Trade history and live stats are persisted to `./data/trades.csv` and `./data/summary.json`.

## Running Tests

```bash
pytest -v
```

## Configuration (`config.yaml`)

All strategy, risk, and cycling parameters are configurable in `config.yaml` (with optional `BOT_SYMBOLS`, `BOT_STARTING_BALANCE`, `BOT_LOG_LEVEL`, and `BOT_DATA_DIR` environment overrides).
