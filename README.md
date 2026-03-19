<div align="center">

# PolyQuantix SDK

**Core Trading Library for Polymarket Binary Options**

[![Python 3.10+](https://img.shields.io/badge/python-3.10+-blue.svg)](https://www.python.org/downloads/)
[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)
[![Platform](https://img.shields.io/badge/platform-polyquantix.com-purple.svg)](https://www.polyquantix.com)

*The shared engine powering all PolyQuantix trading bots — signal consumption, order execution, position tracking, risk management, and real-time analytics.*

[Website](https://www.polyquantix.com) · [Platform](https://platform.polyquantix.com) · [Live Strategies](https://polyquantix.com/pages/strategies.html) · [Documentation](#documentation)

</div>

---

## Overview

The PolyQuantix SDK is the foundational library used by all PolyQuantix trading interfaces (CLI, Telegram, Web, Desktop, Docker). It provides battle-tested modules for every aspect of automated Polymarket trading.

## Architecture

```
┌─────────────────────────────────────────────────┐
│                  Your Bot / App                  │
├─────────────────────────────────────────────────┤
│  SignalClient  │  Trader  │  PositionTracker    │
│  ─────────────────────────────────────────────  │
│  SafetyGuard   │  Dedup   │  HealthMonitor      │
│  ─────────────────────────────────────────────  │
│  BotConfig     │  Logger  │  Models             │
└─────────────────────────────────────────────────┘
         │              │              │
    PolyQuantix    Polymarket     Local Storage
    Signal API     CLOB API       (JSON files)
```

## Modules

| Module | File | Purpose |
|--------|------|---------|
| **Signal Client** | `signal_client.py` | REST client for PolyQuantix Signal API with retry, rate limiting, async support |
| **Trader** | `trader.py` | Polymarket CLOB wrapper with exponential backoff, proxy support, FOK/GTC retry |
| **Position Tracker** | `position_tracker.py` | Position lifecycle, PnL calculation, file locking, CSV export |
| **Safety Guard** | `safety.py` | Risk management — position limits, loss limits, cooldowns, emergency stop |
| **Signal Dedup** | `dedup.py` | Deduplication with batched writes, auto-pruning, file locking |
| **Health Monitor** | `health.py` | Health status tracking with periodic file output for orchestration |
| **Config** | `config.py` | Centralized configuration from env vars with validation |
| **Logger** | `logger.py` | Structured logging with colors, JSON output, secret redaction |
| **Models** | `models.py` | Pydantic models for signals, positions, trades, events |

## Quick Start

```python
from shared.config import BotConfig
from shared.signal_client import SignalClient
from shared.trader import Trader
from shared.safety import SafetyGuard

# Load configuration
config = BotConfig.from_env(".env")

# Initialize components
signals = SignalClient(config.pq_api_url, config.pq_api_key)
trader = Trader(config)
safety = SafetyGuard(config)

# Fetch and trade
for signal in signals.get_live_signals():
    allowed, reason = safety.can_trade(config.trade_amount_usd)
    if allowed:
        result = trader.execute_signal(signal, config.trade_amount_usd)
```

## Configuration

| Variable | Default | Description |
|----------|---------|-------------|
| `PQ_API_KEY` | — | PolyQuantix API key (required) |
| `PQ_API_URL` | `https://api.polyquantix.com` | Signal API endpoint |
| `PM_PRIVATE_KEY` | — | Polymarket wallet private key |
| `PM_API_KEY` | — | Polymarket CLOB API key |
| `PM_API_SECRET` | — | Polymarket CLOB API secret |
| `PM_PASSPHRASE` | — | Polymarket CLOB passphrase |
| `PM_FUNDER` | — | Polymarket proxy wallet address |
| `TRADE_AMOUNT_USD` | `5.0` | Default trade size |
| `MAX_OPEN_POSITIONS` | `4` | Maximum concurrent positions |
| `MAX_DAILY_LOSS_USD` | `50.0` | Daily loss limit |
| `MAX_HOURLY_LOSS_USD` | `25.0` | Hourly loss limit |
| `MAX_CONSECUTIVE_LOSSES` | `5` | Consecutive loss cooldown trigger |
| `POLL_INTERVAL_SEC` | `10` | Signal polling interval |

## Safety System

The `SafetyGuard` validates every trade through 8 sequential checks:

1. **Emergency stop** — manual kill switch (persisted to disk)
2. **Cooldown timer** — 10-min pause after consecutive losses
3. **Max open positions** — concurrent position limit
4. **Max position size** — single trade cap
5. **Daily loss limit** — cumulative daily loss threshold
6. **Hourly loss limit** — rolling 60-min loss cap
7. **Consecutive losses** — triggers cooldown
8. **Max drawdown** — peak-to-trough limit

## License

MIT License — see [LICENSE](LICENSE) for details.

---

<div align="center">

**[PolyQuantix](https://www.polyquantix.com)** — Quantitative Trading on Polymarket

[Create Free Account](https://platform.polyquantix.com/register) · [View Live Strategies](https://polyquantix.com/pages/strategies.html) · [Signal API](https://www.polyquantix.com/pages/api.html)

</div>
