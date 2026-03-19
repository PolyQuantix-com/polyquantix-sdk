"""PolyQuantix Bot Shared Core — signal client, trader, position tracking, safety, health, logging."""

from .models import (
    BotStatus,
    EventType,
    HealthStatus,
    Momentum,
    Position,
    PositionStatus,
    Signal,
    SignalIndicators,
    SignalResponse,
    SignalTokens,
    Strategy,
    StrategyResponse,
    TradeEvent,
    TradeResult,
)
from .config import BotConfig
from .signal_client import SignalClient, AsyncSignalClient
from .trader import Trader, TradeErrorKind
from .dedup import SignalDedup
from .position_tracker import PositionTracker
from .safety import SafetyGuard
from .health import HealthMonitor
from .logger import setup_logging

__all__ = [
    # Models
    "BotStatus",
    "EventType",
    "HealthStatus",
    "Momentum",
    "Position",
    "PositionStatus",
    "Signal",
    "SignalIndicators",
    "SignalResponse",
    "SignalTokens",
    "Strategy",
    "StrategyResponse",
    "TradeEvent",
    "TradeResult",
    # Config
    "BotConfig",
    # Clients
    "SignalClient",
    "AsyncSignalClient",
    # Trading
    "Trader",
    "TradeErrorKind",
    # Dedup
    "SignalDedup",
    # Positions
    "PositionTracker",
    # Safety
    "SafetyGuard",
    # Health
    "HealthMonitor",
    # Logging
    "setup_logging",
]
