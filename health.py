"""Health monitoring with periodic file output and background thread.

Provides ``HealthMonitor`` which:

* Tracks polls, trades, and errors.
* Writes ``data/health.json`` periodically from a background daemon thread.
* Exposes ``get_status()`` for programmatic access.

Usage::

    monitor = HealthMonitor(data_dir="data", version="1.2.0")
    monitor.start()  # starts background writer

    # In your poll loop:
    monitor.record_poll()

    # After a trade:
    monitor.record_trade()

    # On error:
    monitor.record_error("Connection timed out")

    # Shutdown:
    monitor.stop()
"""
from __future__ import annotations

import json
import logging
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List

from .models import HealthStatus

logger = logging.getLogger("pqbot.health")

_DEFAULT_WRITE_INTERVAL = 15.0  # seconds
_MAX_ERRORS = 50


class HealthMonitor:
    """Monitor bot health and write periodic snapshots to disk.

    Args:
        data_dir: Directory for ``health.json``.
        version: Bot version string.
        write_interval_sec: How often to write the health file (seconds).
    """

    def __init__(
        self,
        data_dir: str = "data",
        version: str = "0.0.0",
        write_interval_sec: float = _DEFAULT_WRITE_INTERVAL,
    ):
        self._path = Path(data_dir) / "health.json"
        self._version = version
        self._write_interval = write_interval_sec

        # Counters (thread-safe via lock).
        self._lock = threading.Lock()
        self._start_time = time.monotonic()
        self._last_poll: float = 0.0
        self._signals_received: int = 0
        self._trades_executed: int = 0
        self._errors: List[str] = []
        self._open_positions: int = 0
        self._total_pnl: float = 0.0
        self._daily_pnl: float = 0.0

        # Background writer.
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

    # -----------------------------------------------------------------------
    # Recording
    # -----------------------------------------------------------------------

    def record_poll(self, signals_count: int = 0) -> None:
        """Record a completed poll cycle.

        Args:
            signals_count: Number of signals received in this poll.
        """
        with self._lock:
            self._last_poll = time.time()
            self._signals_received += signals_count

    def record_trade(self) -> None:
        """Record a completed trade execution."""
        with self._lock:
            self._trades_executed += 1

    def record_error(self, message: str) -> None:
        """Record an error message (kept up to the last 50).

        Args:
            message: The error description.
        """
        ts = datetime.now(timezone.utc).isoformat()
        entry = f"[{ts}] {message}"
        with self._lock:
            self._errors.append(entry)
            if len(self._errors) > _MAX_ERRORS:
                self._errors = self._errors[-_MAX_ERRORS:]
        logger.debug("Health error recorded: %s", message)

    def update_positions(self, open_count: int, total_pnl: float, daily_pnl: float) -> None:
        """Update position-related metrics (call from the main loop).

        Args:
            open_count: Current number of open positions.
            total_pnl: Total realised PnL.
            daily_pnl: Today's realised PnL.
        """
        with self._lock:
            self._open_positions = open_count
            self._total_pnl = total_pnl
            self._daily_pnl = daily_pnl

    # -----------------------------------------------------------------------
    # Status snapshot
    # -----------------------------------------------------------------------

    def get_status(self) -> HealthStatus:
        """Build a ``HealthStatus`` snapshot of the current state.

        Returns:
            A ``HealthStatus`` model instance.
        """
        with self._lock:
            uptime = time.monotonic() - self._start_time
            last_poll_iso = (
                datetime.fromtimestamp(self._last_poll, tz=timezone.utc).isoformat()
                if self._last_poll > 0
                else None
            )
            return HealthStatus(
                last_poll=last_poll_iso,
                uptime_sec=round(uptime, 1),
                version=self._version,
                signals_received=self._signals_received,
                trades_executed=self._trades_executed,
                errors=list(self._errors),
                open_positions=self._open_positions,
                total_pnl=self._total_pnl,
                daily_pnl=self._daily_pnl,
            )

    # -----------------------------------------------------------------------
    # File output
    # -----------------------------------------------------------------------

    def _write_health_file(self) -> None:
        """Write the health snapshot to disk."""
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            status = self.get_status()
            self._path.write_text(json.dumps(status.model_dump(), indent=2))
        except Exception as exc:
            logger.warning("Failed to write health file %s: %s", self._path, exc)

    # -----------------------------------------------------------------------
    # Background thread
    # -----------------------------------------------------------------------

    def _writer_loop(self) -> None:
        """Background loop that writes health.json periodically."""
        logger.debug("Health writer thread started (interval=%.1fs)", self._write_interval)
        while not self._stop_event.is_set():
            self._write_health_file()
            self._stop_event.wait(timeout=self._write_interval)
        # Final write on shutdown.
        self._write_health_file()
        logger.debug("Health writer thread stopped")

    def start(self) -> None:
        """Start the background health writer thread.

        Safe to call multiple times — a second call is a no-op if the thread
        is already running.
        """
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._writer_loop, name="health-writer", daemon=True)
        self._thread.start()
        logger.info("Health monitor started (version=%s, interval=%.0fs)", self._version, self._write_interval)

    def stop(self) -> None:
        """Stop the background health writer thread.

        Blocks until the thread exits (with a 5-second timeout).
        """
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=5.0)
            self._thread = None
        logger.info("Health monitor stopped")
