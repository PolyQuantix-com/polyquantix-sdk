"""Pydantic models for the PolyQuantix Signal API and internal bot state.

Provides validated, typed data models for signals, positions, trades,
health status, and WebSocket events. All models use strict validation
with sensible defaults and helper methods for common operations.
"""
from __future__ import annotations

import time
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Literal, Optional

from pydantic import BaseModel, Field, field_validator, model_validator


# ---------------------------------------------------------------------------
# Enums
# ---------------------------------------------------------------------------

class Momentum(str, Enum):
    """Allowed momentum indicator values."""
    STRONG_UP = "strong_up"
    UP = "up"
    NEUTRAL = "neutral"
    DOWN = "down"
    STRONG_DOWN = "strong_down"


class PositionStatus(str, Enum):
    """Lifecycle status of a position."""
    OPEN = "open"
    CLOSED = "closed"
    ERROR = "error"


class EventType(str, Enum):
    """WebSocket trade event types."""
    SIGNAL_NEW = "signal_new"
    SIGNAL_RESOLVED = "signal_resolved"
    TRADE_OPENED = "trade_opened"
    TRADE_CLOSED = "trade_closed"
    ERROR = "error"
    HEALTH = "health"


# ---------------------------------------------------------------------------
# Signal models
# ---------------------------------------------------------------------------

class SignalIndicators(BaseModel):
    """Numeric indicators attached to a signal."""

    model_config = {"from_attributes": True, "populate_by_name": True}

    buy_ratio: float = Field(default=0.0, ge=0.0, le=1.0, description="Buy-side ratio [0, 1].")
    obi: float = Field(default=0.0, description="Order-book imbalance.")
    vol_trend: float = Field(default=0.0, description="Volume trend metric.")
    atr_pct: float = Field(default=0.0, ge=0.0, description="ATR as percentage of price.")
    mro: float = Field(default=0.0, alias="mro", description="Mean-reversion oscillator.")  # noqa: N815
    momentum: Optional[Momentum] = Field(default=None, description="Categorical momentum.")

    @field_validator("momentum", mode="before")
    @classmethod
    def _coerce_momentum(cls, v: Any) -> Optional[str]:
        """Accept loose strings and coerce to the enum or None."""
        if v is None or v == "":
            return None
        if isinstance(v, str):
            return v.strip().lower()
        return v


class SignalTokens(BaseModel):
    """Polymarket token IDs for a signal."""

    model_config = {"from_attributes": True}

    buy_token: str = Field(default="", description="Token to buy for this signal direction.")
    up_token: str = Field(default="", description="YES / UP token ID.")
    down_token: str = Field(default="", description="NO / DOWN token ID.")


class Signal(BaseModel):
    """A single trading signal from the PolyQuantix API."""

    model_config = {"from_attributes": True}

    id: int = Field(description="Unique signal identifier.")
    strategy_id: int = Field(description="Strategy that generated this signal.")
    strategy_name: str = Field(default="", description="Human-readable strategy name.")
    asset: str = Field(description="Asset / market slug.")
    side: Literal["UP", "DOWN"] = Field(description="Signal direction.")
    entry_price: float = Field(gt=0, le=1.0, description="Entry price (0, 1].")
    delta_pct: float = Field(description="Price delta percentage at signal time.")
    elapsed_sec: int = Field(default=0, ge=0, description="Seconds since signal was created.")
    indicators: SignalIndicators = Field(default_factory=SignalIndicators)
    tokens: SignalTokens = Field(default_factory=SignalTokens)
    status: str = Field(default="open", description="Signal status (open/resolved/expired).")
    outcome_pnl: Optional[float] = Field(default=None, description="Outcome PnL if resolved.")
    created_at: Optional[str] = Field(default=None, description="ISO-8601 creation timestamp.")
    resolved_at: Optional[str] = Field(default=None, description="ISO-8601 resolution timestamp.")

    @field_validator("side", mode="before")
    @classmethod
    def _upper_side(cls, v: str) -> str:
        """Normalise side to uppercase."""
        return v.upper() if isinstance(v, str) else v

    # -- helpers --

    @property
    def buy_token_id(self) -> str:
        """Return the token ID to buy for this signal direction.

        Falls back to up_token / down_token when buy_token is not set.
        """
        if self.tokens.buy_token:
            return self.tokens.buy_token
        return self.tokens.up_token if self.side == "UP" else self.tokens.down_token

    def is_expired(self, max_age_sec: int = 300) -> bool:
        """Return True if the signal is older than *max_age_sec*.

        Uses ``elapsed_sec`` (provided by the API) when available, otherwise
        parses ``created_at`` and compares to the current UTC time.
        """
        if self.elapsed_sec > 0:
            return self.elapsed_sec > max_age_sec
        if self.created_at:
            try:
                created = datetime.fromisoformat(self.created_at.replace("Z", "+00:00"))
                age = (datetime.now(timezone.utc) - created).total_seconds()
                return age > max_age_sec
            except (ValueError, TypeError):
                pass
        return False


class SignalResponse(BaseModel):
    """Paginated response envelope for signal endpoints."""

    model_config = {"from_attributes": True}

    items: list[Signal] = Field(default_factory=list)
    total: int = Field(default=0, ge=0)
    message: str = ""
    page: int = Field(default=1, ge=1)


# ---------------------------------------------------------------------------
# Position / Trade models
# ---------------------------------------------------------------------------

class Position(BaseModel):
    """A tracked trading position (open or closed)."""

    model_config = {"from_attributes": True}

    signal_id: int
    strategy_id: int
    asset: str
    side: str
    entry_price: float = Field(gt=0)
    amount_usd: float = Field(gt=0)
    order_id: str
    token_id: str
    opened_at: str  # ISO-8601
    status: PositionStatus = PositionStatus.OPEN
    exit_price: Optional[float] = Field(default=None, ge=0)
    pnl: Optional[float] = None
    closed_at: Optional[str] = None

    @property
    def is_profitable(self) -> bool:
        """Return True if the closed PnL is positive."""
        return (self.pnl or 0.0) > 0.0

    @property
    def age_seconds(self) -> float:
        """Seconds since the position was opened."""
        try:
            opened = datetime.fromisoformat(self.opened_at.replace("Z", "+00:00"))
            return (datetime.now(timezone.utc) - opened).total_seconds()
        except (ValueError, TypeError):
            return 0.0

    @property
    def holding_duration_str(self) -> str:
        """Human-readable holding duration (e.g. '2h 13m')."""
        secs = int(self.age_seconds)
        if secs < 60:
            return f"{secs}s"
        if secs < 3600:
            return f"{secs // 60}m {secs % 60}s"
        hours = secs // 3600
        mins = (secs % 3600) // 60
        return f"{hours}h {mins}m"


class TradeResult(BaseModel):
    """Result of a trade execution attempt."""

    model_config = {"from_attributes": True}

    success: bool
    order_id: Optional[str] = None
    error: Optional[str] = None
    signal_id: int = 0
    amount_usd: float = Field(default=0.0, ge=0)


# ---------------------------------------------------------------------------
# Strategy model
# ---------------------------------------------------------------------------

class Strategy(BaseModel):
    """A strategy definition from the API."""

    model_config = {"from_attributes": True}

    id: int
    display_name: str = ""
    group_name: str = ""
    tier_required: str = ""
    backtest_trades: int = Field(default=0, ge=0)
    backtest_win_rate: Optional[float] = Field(default=None, ge=0, le=1)
    backtest_total_pnl: Optional[float] = None
    backtest_sharpe: Optional[float] = None


class StrategyResponse(BaseModel):
    """Response envelope for the strategies endpoint."""

    model_config = {"from_attributes": True}

    items: list[Strategy] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# Bot status model
# ---------------------------------------------------------------------------

class BotStatus(BaseModel):
    """Aggregate runtime status of the bot."""

    model_config = {"from_attributes": True}

    running: bool = False
    auto_trade: bool = False
    last_poll: Optional[str] = None
    signals_received: int = Field(default=0, ge=0)
    trades_executed: int = Field(default=0, ge=0)
    open_positions: int = Field(default=0, ge=0)
    total_pnl: float = 0.0
    daily_pnl: float = 0.0
    uptime_sec: int = Field(default=0, ge=0)


# ---------------------------------------------------------------------------
# Health status model
# ---------------------------------------------------------------------------

class HealthStatus(BaseModel):
    """Snapshot of bot health for monitoring and alerting."""

    model_config = {"from_attributes": True}

    last_poll: Optional[str] = Field(default=None, description="ISO-8601 last poll timestamp.")
    uptime_sec: float = Field(default=0.0, ge=0, description="Seconds since bot started.")
    version: str = Field(default="0.0.0", description="Bot version string.")
    signals_received: int = Field(default=0, ge=0)
    trades_executed: int = Field(default=0, ge=0)
    errors: list[str] = Field(default_factory=list, description="Recent error messages (last 50).")
    open_positions: int = Field(default=0, ge=0)
    total_pnl: float = 0.0
    daily_pnl: float = 0.0
    timestamp: str = Field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat(),
        description="When this snapshot was taken.",
    )


# ---------------------------------------------------------------------------
# WebSocket / Trade event model
# ---------------------------------------------------------------------------

class TradeEvent(BaseModel):
    """A real-time event suitable for WebSocket broadcast."""

    model_config = {"from_attributes": True}

    event_type: EventType = Field(description="Type of event.")
    payload: dict[str, Any] = Field(default_factory=dict, description="Event-specific data.")
    timestamp: str = Field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat(),
        description="ISO-8601 event timestamp.",
    )

    @classmethod
    def from_trade(cls, trade: TradeResult, event_type: EventType = EventType.TRADE_OPENED) -> "TradeEvent":
        """Create a TradeEvent from a TradeResult."""
        return cls(
            event_type=event_type,
            payload=trade.model_dump(),
        )

    @classmethod
    def from_signal(cls, signal: Signal, event_type: EventType = EventType.SIGNAL_NEW) -> "TradeEvent":
        """Create a TradeEvent from a Signal."""
        return cls(
            event_type=event_type,
            payload=signal.model_dump(),
        )

    @classmethod
    def error_event(cls, message: str) -> "TradeEvent":
        """Create an error event."""
        return cls(
            event_type=EventType.ERROR,
            payload={"error": message},
        )
