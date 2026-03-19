"""Risk management — position limits, loss limits, cooldowns, and emergency stop.

Provides ``SafetyGuard`` to gate every trade decision through a comprehensive
set of risk checks:

* Maximum open positions.
* Maximum single-position size.
* Daily and hourly loss limits.
* Consecutive loss pause with configurable cooldown timer.
* Maximum drawdown vs initial capital.
* Thread-safe, file-locked emergency stop.

Every check (both allow and deny) is logged for auditability.
"""
from __future__ import annotations

import fcntl
import json
import logging
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Tuple

from .config import BotConfig
from .position_tracker import PositionTracker

logger = logging.getLogger("pqbot.safety")

_DEFAULT_COOLDOWN_MINUTES = 10


class SafetyGuard:
    """Gate trades through risk limits and safety checks.

    All check results (allowed and blocked) are logged at INFO level for
    a complete audit trail.

    Args:
        config: The bot configuration.
        tracker: The position tracker for PnL and position data.
        cooldown_minutes: Minutes to pause after hitting the consecutive-loss limit.
        initial_capital: Starting capital for drawdown calculations.
    """

    def __init__(
        self,
        config: BotConfig,
        tracker: PositionTracker,
        cooldown_minutes: int = _DEFAULT_COOLDOWN_MINUTES,
        initial_capital: float = 0.0,
    ):
        self._config = config
        self._tracker = tracker
        self._cooldown_minutes = cooldown_minutes
        self._initial_capital = initial_capital

        self._emergency_stop = False
        self._cooldown_until: float = 0.0  # Unix timestamp when cooldown expires
        self._stop_file = Path(config.data_dir) / "emergency_stop"

        # Check for persisted emergency stop.
        self._load_emergency_stop()

    # -----------------------------------------------------------------------
    # Emergency stop (file-locked persistence)
    # -----------------------------------------------------------------------

    def _load_emergency_stop(self) -> None:
        """Load the persisted emergency stop state from disk."""
        try:
            if self._stop_file.exists():
                self._emergency_stop = True
                logger.warning("Emergency stop is ACTIVE (persisted from previous session)")
        except OSError as exc:
            logger.error("Failed to check emergency stop file: %s", exc)

    def set_emergency_stop(self, active: bool = True) -> None:
        """Activate or deactivate the emergency stop.

        The state is persisted to disk with file locking so that it survives
        restarts and is safe across multiple processes.

        Args:
            active: True to activate, False to clear.
        """
        self._emergency_stop = active
        try:
            self._stop_file.parent.mkdir(parents=True, exist_ok=True)
            if active:
                with open(self._stop_file, "w") as fh:
                    fcntl.flock(fh, fcntl.LOCK_EX)
                    try:
                        fh.write(datetime.now(timezone.utc).isoformat())
                    finally:
                        fcntl.flock(fh, fcntl.LOCK_UN)
                logger.warning("EMERGENCY STOP activated")
            else:
                self._stop_file.unlink(missing_ok=True)
                logger.info("Emergency stop cleared")
        except OSError as exc:
            logger.error("Failed to persist emergency stop state: %s", exc)

    @property
    def is_stopped(self) -> bool:
        """Return True if the emergency stop is active."""
        return self._emergency_stop

    # -----------------------------------------------------------------------
    # Cooldown management
    # -----------------------------------------------------------------------

    def _activate_cooldown(self) -> None:
        """Start the cooldown timer after hitting the consecutive-loss limit."""
        self._cooldown_until = time.time() + (self._cooldown_minutes * 60)
        logger.warning(
            "Cooldown activated: trading paused for %d minutes (until %s)",
            self._cooldown_minutes,
            datetime.fromtimestamp(self._cooldown_until, tz=timezone.utc).isoformat(),
        )

    def _is_in_cooldown(self) -> bool:
        """Return True if the cooldown timer is still active."""
        if self._cooldown_until <= 0:
            return False
        if time.time() < self._cooldown_until:
            return True
        # Cooldown expired.
        self._cooldown_until = 0.0
        logger.info("Cooldown period expired — trading resumed")
        return False

    # -----------------------------------------------------------------------
    # Core safety check
    # -----------------------------------------------------------------------

    def can_trade(self, amount_usd: float = 0.0) -> Tuple[bool, str]:
        """Check whether a trade of the given size is permitted.

        Runs all safety checks in order.  Both allowed and blocked outcomes
        are logged for auditability.

        Args:
            amount_usd: The proposed trade size in USD.

        Returns:
            A tuple of ``(allowed, reason)``.
        """
        # 1. Emergency stop.
        if self._emergency_stop:
            reason = "Emergency stop is active"
            logger.info("BLOCKED: %s", reason)
            return False, reason

        # 2. Cooldown.
        if self._is_in_cooldown():
            remaining = int(self._cooldown_until - time.time())
            reason = f"Cooldown active — {remaining}s remaining"
            logger.info("BLOCKED: %s", reason)
            return False, reason

        # 3. Max open positions.
        if self._tracker.open_count >= self._config.max_open_positions:
            reason = f"Max open positions reached ({self._tracker.open_count}/{self._config.max_open_positions})"
            logger.info("BLOCKED: %s", reason)
            return False, reason

        # 4. Max single-position size.
        if amount_usd > self._config.max_position_usd:
            reason = f"Amount ${amount_usd:.2f} exceeds max position ${self._config.max_position_usd:.2f}"
            logger.info("BLOCKED: %s", reason)
            return False, reason

        # 5. Daily loss limit.
        daily_pnl = self._tracker.daily_pnl
        if daily_pnl < -self._config.max_daily_loss_usd:
            reason = (
                f"Daily loss limit hit (${daily_pnl:.2f} / "
                f"-${self._config.max_daily_loss_usd:.2f})"
            )
            logger.info("BLOCKED: %s", reason)
            return False, reason

        # 6. Hourly loss limit.
        hourly_pnl = self._tracker.hourly_pnl
        if hourly_pnl < -self._config.max_hourly_loss_usd:
            reason = (
                f"Hourly loss limit hit (${hourly_pnl:.2f} / "
                f"-${self._config.max_hourly_loss_usd:.2f})"
            )
            logger.info("BLOCKED: %s", reason)
            return False, reason

        # 7. Consecutive losses (with cooldown trigger).
        consec = self._tracker.recent_losses(self._config.max_consecutive_losses)
        if consec >= self._config.max_consecutive_losses:
            self._activate_cooldown()
            reason = (
                f"Consecutive losses: {consec} (limit: {self._config.max_consecutive_losses}) "
                f"— cooldown started for {self._cooldown_minutes}m"
            )
            logger.info("BLOCKED: %s", reason)
            return False, reason

        # 8. Max drawdown.
        if self._initial_capital > 0:
            total_pnl = self._tracker.total_pnl
            if total_pnl < -self._config.max_drawdown_usd:
                reason = (
                    f"Max drawdown exceeded (PnL=${total_pnl:.2f} / "
                    f"-${self._config.max_drawdown_usd:.2f})"
                )
                logger.info("BLOCKED: %s", reason)
                return False, reason

        # All checks passed.
        logger.info(
            "ALLOWED: trade $%.2f (open=%d, daily_pnl=$%.2f, hourly_pnl=$%.2f, consec_loss=%d)",
            amount_usd, self._tracker.open_count, daily_pnl, hourly_pnl, consec,
        )
        return True, "OK"

    # -----------------------------------------------------------------------
    # Status / introspection
    # -----------------------------------------------------------------------

    def get_status(self) -> Dict[str, object]:
        """Return a dict with the current state of all safety checks.

        Useful for dashboards, health endpoints, and debugging.

        Returns:
            A dict with all current limits, states, and counters.
        """
        consec = self._tracker.recent_losses(self._config.max_consecutive_losses)
        cooldown_remaining = max(0, int(self._cooldown_until - time.time())) if self._cooldown_until > 0 else 0

        return {
            "emergency_stop": self._emergency_stop,
            "cooldown_active": self._is_in_cooldown(),
            "cooldown_remaining_sec": cooldown_remaining,
            "cooldown_minutes_config": self._cooldown_minutes,
            "open_positions": self._tracker.open_count,
            "max_open_positions": self._config.max_open_positions,
            "daily_pnl": self._tracker.daily_pnl,
            "max_daily_loss_usd": self._config.max_daily_loss_usd,
            "hourly_pnl": self._tracker.hourly_pnl,
            "max_hourly_loss_usd": self._config.max_hourly_loss_usd,
            "consecutive_losses": consec,
            "max_consecutive_losses": self._config.max_consecutive_losses,
            "total_pnl": self._tracker.total_pnl,
            "max_drawdown_usd": self._config.max_drawdown_usd,
            "initial_capital": self._initial_capital,
        }
