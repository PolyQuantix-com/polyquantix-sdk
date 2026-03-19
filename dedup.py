"""Signal deduplication with batched writes, file locking, and configurable pruning.

Tracks processed signal IDs to prevent duplicate trades.  Writes are batched
and flushed to disk every ``flush_interval_sec`` seconds (default 10) rather
than on every ``mark_processed()`` call, reducing I/O load significantly.

Multi-process safety is ensured via ``fcntl`` file locking on Linux / macOS.
"""
from __future__ import annotations

import fcntl
import json
import logging
import threading
import time
from pathlib import Path
from typing import Dict, Iterable, Optional

logger = logging.getLogger("pqbot.dedup")

_DEFAULT_PRUNE_AGE_SEC = 86_400  # 24 hours
_DEFAULT_FLUSH_INTERVAL = 10.0  # seconds


class SignalDedup:
    """Track processed signal IDs to avoid duplicate trades.

    Args:
        data_dir: Directory where ``processed.json`` is stored.
        prune_age_sec: Entries older than this are pruned on load and flush.
        flush_interval_sec: Minimum seconds between disk writes.
    """

    def __init__(
        self,
        data_dir: str = "data",
        prune_age_sec: int = _DEFAULT_PRUNE_AGE_SEC,
        flush_interval_sec: float = _DEFAULT_FLUSH_INTERVAL,
    ):
        self._path = Path(data_dir) / "processed.json"
        self._prune_age_sec = prune_age_sec
        self._flush_interval = flush_interval_sec

        self._processed: Dict[str, float] = {}  # signal_id_str -> timestamp
        self._dirty = False
        self._last_flush: float = 0.0
        self._last_prune: float = 0.0
        self._total_processed: int = 0
        self._lock = threading.Lock()

        self._load()

    # -----------------------------------------------------------------------
    # Persistence
    # -----------------------------------------------------------------------

    def _lock_file(self, fh, exclusive: bool = True) -> None:
        """Acquire an fcntl advisory lock on the open file handle.

        Args:
            fh: An open file object.
            exclusive: If True, acquire an exclusive (write) lock.
        """
        op = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
        try:
            fcntl.flock(fh, op | fcntl.LOCK_NB)
        except BlockingIOError:
            # Another process holds the lock — block and wait.
            fcntl.flock(fh, op)

    def _unlock_file(self, fh) -> None:
        """Release the advisory lock."""
        fcntl.flock(fh, fcntl.LOCK_UN)

    def _load(self) -> None:
        """Load processed IDs from disk with file locking."""
        try:
            if not self._path.exists():
                return
            with open(self._path, "r") as fh:
                self._lock_file(fh, exclusive=False)
                try:
                    data = json.load(fh)
                    self._processed = {str(k): float(v) for k, v in data.items()}
                    self._total_processed = len(self._processed)
                finally:
                    self._unlock_file(fh)
            self._prune()
            logger.debug("Loaded %d processed signal IDs from %s", len(self._processed), self._path)
        except Exception as exc:
            logger.warning("Failed to load dedup state from %s: %s", self._path, exc)

    def _save(self) -> None:
        """Persist current state to disk with file locking."""
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            with open(self._path, "w") as fh:
                self._lock_file(fh, exclusive=True)
                try:
                    json.dump(self._processed, fh)
                finally:
                    self._unlock_file(fh)
            self._last_flush = time.monotonic()
            self._dirty = False
        except Exception as exc:
            logger.warning("Failed to save dedup state to %s: %s", self._path, exc)

    def _maybe_flush(self) -> None:
        """Flush to disk if the buffer is dirty and enough time has elapsed."""
        if not self._dirty:
            return
        now = time.monotonic()
        if (now - self._last_flush) >= self._flush_interval:
            self._save()

    def flush(self) -> None:
        """Force an immediate flush to disk (thread-safe).

        Call this during shutdown to ensure no data is lost.
        """
        with self._lock:
            if self._dirty:
                self._save()

    # -----------------------------------------------------------------------
    # Pruning
    # -----------------------------------------------------------------------

    def _prune(self) -> None:
        """Remove entries older than ``prune_age_sec``."""
        cutoff = time.time() - self._prune_age_sec
        before = len(self._processed)
        self._processed = {k: v for k, v in self._processed.items() if v > cutoff}
        pruned = before - len(self._processed)
        if pruned:
            logger.debug("Pruned %d expired signal IDs (cutoff=%ds)", pruned, self._prune_age_sec)
            self._dirty = True
        self._last_prune = time.time()

    # -----------------------------------------------------------------------
    # Public API
    # -----------------------------------------------------------------------

    def is_new(self, signal_id: int) -> bool:
        """Return True if *signal_id* has not been processed.

        Args:
            signal_id: The signal ID to check.
        """
        with self._lock:
            return str(signal_id) not in self._processed

    def mark_processed(self, signal_id: int) -> None:
        """Record that *signal_id* has been processed.

        The write is batched — the data will be flushed to disk on the
        next flush cycle (every ``flush_interval_sec`` seconds).

        Args:
            signal_id: The signal ID to mark.
        """
        with self._lock:
            self._processed[str(signal_id)] = time.time()
            self._dirty = True
            self._total_processed += 1
            self._maybe_flush()

    def mark_many(self, signal_ids: Iterable[int]) -> None:
        """Mark multiple signal IDs as processed in a single batch.

        More efficient than calling ``mark_processed()`` in a loop.

        Args:
            signal_ids: Iterable of signal IDs.
        """
        with self._lock:
            now = time.time()
            count = 0
            for sid in signal_ids:
                self._processed[str(sid)] = now
                count += 1
            if count:
                self._dirty = True
                self._total_processed += count
                self._maybe_flush()
                logger.debug("Marked %d signals as processed (batch)", count)

    def processed_count(self) -> int:
        """Return the number of currently tracked (non-pruned) signal IDs."""
        with self._lock:
            return len(self._processed)

    def reset(self) -> None:
        """Clear all tracked signal IDs and flush to disk."""
        with self._lock:
            self._processed.clear()
            self._dirty = True
            self._save()
            logger.info("Dedup state reset — all signal IDs cleared")

    def get_stats(self) -> Dict[str, object]:
        """Return diagnostic statistics about the dedup tracker.

        Returns:
            A dict with keys: ``active_count``, ``total_ever_processed``,
            ``last_prune``, ``last_flush``, ``prune_age_sec``, ``file_path``,
            ``file_size_bytes``.
        """
        with self._lock:
            file_size = 0
            try:
                if self._path.exists():
                    file_size = self._path.stat().st_size
            except OSError:
                pass

            return {
                "active_count": len(self._processed),
                "total_ever_processed": self._total_processed,
                "last_prune": self._last_prune,
                "last_flush": self._last_flush,
                "prune_age_sec": self._prune_age_sec,
                "file_path": str(self._path),
                "file_size_bytes": file_size,
            }
