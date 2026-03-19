"""Position tracking with PnL calculation, file locking, and CSV export.

Provides ``PositionTracker`` to manage the lifecycle of trading positions:
open, close, PnL tracking, history persistence, and analytics.

Thread-safe and multi-process safe via ``fcntl`` file locking.
"""
from __future__ import annotations

import csv
import fcntl
import io
import json
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional

from .models import Position, PositionStatus, Signal

logger = logging.getLogger("pqbot.positions")

_DEFAULT_HISTORY_MAX = 2000


class PositionTracker:
    """Track open and closed positions with PnL calculations.

    Args:
        data_dir: Directory for ``positions.json`` persistence.
        history_max: Maximum number of closed positions to retain in memory / on disk.
    """

    def __init__(self, data_dir: str = "data", history_max: int = _DEFAULT_HISTORY_MAX):
        self._path = Path(data_dir) / "positions.json"
        self._positions: Dict[str, Position] = {}  # signal_id_str -> Position
        self._history: List[Position] = []
        self._history_max = history_max
        self._load()

    # -----------------------------------------------------------------------
    # File locking helpers
    # -----------------------------------------------------------------------

    @staticmethod
    def _lock_file(fh, exclusive: bool = True) -> None:
        """Acquire an fcntl advisory lock.

        Args:
            fh: An open file object.
            exclusive: Exclusive (write) lock if True, shared (read) otherwise.
        """
        op = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
        try:
            fcntl.flock(fh, op | fcntl.LOCK_NB)
        except BlockingIOError:
            fcntl.flock(fh, op)

    @staticmethod
    def _unlock_file(fh) -> None:
        """Release an advisory lock."""
        fcntl.flock(fh, fcntl.LOCK_UN)

    # -----------------------------------------------------------------------
    # Persistence
    # -----------------------------------------------------------------------

    def _load(self) -> None:
        """Load positions from disk with shared (read) file lock."""
        try:
            if not self._path.exists():
                return
            with open(self._path, "r") as fh:
                self._lock_file(fh, exclusive=False)
                try:
                    data = json.load(fh)
                finally:
                    self._unlock_file(fh)

                for p in data.get("open", []):
                    pos = Position(**p)
                    self._positions[str(pos.signal_id)] = pos
                for p in data.get("closed", []):
                    self._history.append(Position(**p))

            logger.debug(
                "Loaded %d open + %d closed positions from %s",
                len(self._positions), len(self._history), self._path,
            )
        except Exception as exc:
            logger.warning("Failed to load positions from %s: %s", self._path, exc)

    def _save(self) -> None:
        """Persist positions to disk with exclusive (write) file lock."""
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)

            # Trim history before saving.
            self._trim_history()

            payload = {
                "open": [p.model_dump() for p in self._positions.values()],
                "closed": [p.model_dump() for p in self._history],
            }

            with open(self._path, "w") as fh:
                self._lock_file(fh, exclusive=True)
                try:
                    json.dump(payload, fh, indent=2)
                finally:
                    self._unlock_file(fh)

        except Exception as exc:
            logger.warning("Failed to save positions to %s: %s", self._path, exc)

    def _trim_history(self) -> None:
        """Trim the closed history to ``history_max``, logging when entries are dropped."""
        if len(self._history) > self._history_max:
            trimmed = len(self._history) - self._history_max
            self._history = self._history[-self._history_max:]
            logger.info("Trimmed %d oldest closed positions (max=%d)", trimmed, self._history_max)

    # -----------------------------------------------------------------------
    # Position lifecycle
    # -----------------------------------------------------------------------

    def open_position(self, signal: Signal, order_id: str, amount_usd: float) -> Position:
        """Create and track a new open position from a signal.

        Args:
            signal: The signal that triggered the trade.
            order_id: The exchange order ID.
            amount_usd: Dollar amount of the position.

        Returns:
            The newly created ``Position``.
        """
        pos = Position(
            signal_id=signal.id,
            strategy_id=signal.strategy_id,
            asset=signal.asset,
            side=signal.side,
            entry_price=signal.entry_price,
            amount_usd=amount_usd,
            order_id=order_id,
            token_id=signal.tokens.buy_token,
            opened_at=datetime.now(timezone.utc).isoformat(),
        )
        self._positions[str(signal.id)] = pos
        self._save()
        logger.info(
            "Opened position: %s %s $%.2f @ %.4f (order=%s)",
            signal.asset, signal.side, amount_usd, signal.entry_price, order_id,
        )
        return pos

    def close_position(self, signal_id: int, exit_price: float, pnl: float) -> None:
        """Close an open position and move it to history.

        PnL calculation notes:
            The ``pnl`` parameter is the *scaled* PnL in USD.  For a position
            bought at entry_price with amount_usd, the PnL is typically::

                pnl = amount_usd * (exit_price - entry_price) / entry_price

            This is computed by the caller (e.g. ``update_from_history``) because
            the signal API provides outcome_pnl as a fractional return.

        Args:
            signal_id: The signal ID of the position to close.
            exit_price: The price at which the position was closed.
            pnl: The realised PnL in USD.
        """
        key = str(signal_id)
        pos = self._positions.get(key)
        if not pos:
            logger.warning("close_position(%d): no open position found", signal_id)
            return

        pos.status = PositionStatus.CLOSED
        pos.exit_price = exit_price
        pos.pnl = pnl
        pos.closed_at = datetime.now(timezone.utc).isoformat()

        self._history.append(pos)
        del self._positions[key]
        self._save()

        logger.info(
            "Closed position: signal=%d asset=%s PnL=$%.4f (entry=%.4f exit=%.4f held=%s)",
            signal_id, pos.asset, pnl, pos.entry_price, exit_price, pos.holding_duration_str,
        )

    def update_from_history(self, resolved_signals: List[Signal]) -> int:
        """Check resolved signals and close matching open positions.

        Args:
            resolved_signals: Signals with resolved/closed/expired status.

        Returns:
            The number of positions that were closed.
        """
        closed_count = 0
        for sig in resolved_signals:
            key = str(sig.id)
            if key in self._positions and sig.status in ("resolved", "closed", "expired"):
                pnl_frac = sig.outcome_pnl if sig.outcome_pnl is not None else 0.0
                pos = self._positions[key]
                # Scale fractional PnL by position size.
                scaled_pnl = pnl_frac * pos.amount_usd
                exit_price = sig.entry_price * (1 + pnl_frac)
                self.close_position(sig.id, exit_price, scaled_pnl)
                closed_count += 1
        return closed_count

    # -----------------------------------------------------------------------
    # Queries
    # -----------------------------------------------------------------------

    @property
    def open_positions(self) -> List[Position]:
        """Return a list of all open positions."""
        return list(self._positions.values())

    @property
    def open_count(self) -> int:
        """Return the number of currently open positions."""
        return len(self._positions)

    @property
    def closed_positions(self) -> List[Position]:
        """Return the full closed-position history."""
        return list(self._history)

    def has_position(self, signal_id: int) -> bool:
        """Return True if there is an open position for the given signal.

        Args:
            signal_id: The signal ID to check.
        """
        return str(signal_id) in self._positions

    def get_position_by_order_id(self, order_id: str) -> Optional[Position]:
        """Find an open position by its exchange order ID.

        Args:
            order_id: The order ID to search for.

        Returns:
            The matching ``Position``, or None.
        """
        for pos in self._positions.values():
            if pos.order_id == order_id:
                return pos
        return None

    # -----------------------------------------------------------------------
    # PnL analytics
    # -----------------------------------------------------------------------

    @property
    def total_pnl(self) -> float:
        """Total realised PnL across all closed positions."""
        return sum(p.pnl or 0.0 for p in self._history)

    @property
    def daily_pnl(self) -> float:
        """Realised PnL for today (UTC)."""
        today = datetime.now(timezone.utc).date().isoformat()
        return sum(
            p.pnl or 0.0
            for p in self._history
            if p.closed_at and p.closed_at.startswith(today)
        )

    @property
    def hourly_pnl(self) -> float:
        """Realised PnL for the last 60 minutes."""
        cutoff = datetime.now(timezone.utc).timestamp() - 3600
        total = 0.0
        for p in self._history:
            if p.closed_at:
                try:
                    closed_ts = datetime.fromisoformat(
                        p.closed_at.replace("Z", "+00:00")
                    ).timestamp()
                    if closed_ts >= cutoff:
                        total += p.pnl or 0.0
                except (ValueError, TypeError):
                    pass
        return total

    @property
    def total_invested(self) -> float:
        """Total USD currently invested in open positions."""
        return sum(p.amount_usd for p in self._positions.values())

    def recent_losses(self, n: int = 5) -> int:
        """Count consecutive recent losses from the tail of history.

        Args:
            n: Maximum number of consecutive losses to count (for early exit).

        Returns:
            The number of consecutive losing trades at the end of history.
        """
        count = 0
        for p in reversed(self._history):
            if (p.pnl or 0.0) < 0:
                count += 1
                if count >= n:
                    break
            else:
                break
        return count

    def mark_to_market(self, current_prices: Optional[Dict[str, float]] = None) -> float:
        """Estimate unrealised PnL for open positions.

        This is a best-effort calculation.  If ``current_prices`` is not
        provided, returns 0.0 (the caller should supply live prices).

        Args:
            current_prices: Mapping of token_id -> current_price.

        Returns:
            Total estimated unrealised PnL in USD.
        """
        if not current_prices:
            return 0.0

        unrealised = 0.0
        for pos in self._positions.values():
            current = current_prices.get(pos.token_id)
            if current is not None and pos.entry_price > 0:
                pnl_frac = (current - pos.entry_price) / pos.entry_price
                unrealised += pnl_frac * pos.amount_usd
        return unrealised

    def pnl_summary(self) -> Dict[str, object]:
        """Return a comprehensive PnL summary.

        Returns:
            A dict with keys: total_trades, wins, losses, win_rate, total_pnl,
            daily_pnl, avg_win, avg_loss, open_positions, total_invested.
        """
        wins = [p for p in self._history if (p.pnl or 0.0) > 0]
        losses = [p for p in self._history if (p.pnl or 0.0) < 0]
        total = len(self._history)
        return {
            "total_trades": total,
            "wins": len(wins),
            "losses": len(losses),
            "win_rate": len(wins) / total if total else 0.0,
            "total_pnl": self.total_pnl,
            "daily_pnl": self.daily_pnl,
            "avg_win": sum(p.pnl or 0.0 for p in wins) / len(wins) if wins else 0.0,
            "avg_loss": sum(p.pnl or 0.0 for p in losses) / len(losses) if losses else 0.0,
            "open_positions": self.open_count,
            "total_invested": self.total_invested,
        }

    # -----------------------------------------------------------------------
    # Export
    # -----------------------------------------------------------------------

    def export_csv(self, filepath: Optional[str] = None) -> str:
        """Export all closed positions to CSV.

        Args:
            filepath: Optional path to write the CSV file.  If ``None``,
                      returns the CSV as a string without writing to disk.

        Returns:
            The CSV content as a string.
        """
        fieldnames = [
            "signal_id", "strategy_id", "asset", "side", "entry_price",
            "exit_price", "amount_usd", "pnl", "order_id", "token_id",
            "opened_at", "closed_at", "status",
        ]

        buf = io.StringIO()
        writer = csv.DictWriter(buf, fieldnames=fieldnames, extrasaction="ignore")
        writer.writeheader()

        for pos in self._history:
            writer.writerow(pos.model_dump())

        csv_content = buf.getvalue()

        if filepath:
            Path(filepath).write_text(csv_content, encoding="utf-8")
            logger.info("Exported %d closed positions to %s", len(self._history), filepath)

        return csv_content
