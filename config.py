"""Unified bot configuration from environment variables, .env files, and CLI args.

All numeric fields have min/max bounds enforced at load time.  Secrets are
redacted when the config is serialised for logging via ``to_safe_dict()``.
"""
from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import List

try:
    from dotenv import load_dotenv
except ImportError:  # pragma: no cover
    def load_dotenv(*a, **kw):  # type: ignore[misc]
        """No-op stub when python-dotenv is not installed."""

logger = logging.getLogger("pqbot.config")

# Secrets that must be redacted in logs / serialised output.
_SECRET_FIELDS = frozenset({
    "pq_api_key",
    "pm_private_key",
    "pm_api_key",
    "pm_api_secret",
    "pm_passphrase",
    "pm_funder",
    "pm_proxy_url",
    "pq_api_keys",
})

_URL_RE = re.compile(r"^https?://[^\s/$.?#].[^\s]*$", re.IGNORECASE)


def _clamp(value: float, lo: float, hi: float, name: str) -> float:
    """Clamp *value* to [lo, hi] and warn if it was out of bounds."""
    if value < lo:
        logger.warning("Config %s=%.4f below minimum %.4f — clamped", name, value, lo)
        return lo
    if value > hi:
        logger.warning("Config %s=%.4f above maximum %.4f — clamped", name, value, hi)
        return hi
    return value


def _clamp_int(value: int, lo: int, hi: int, name: str) -> int:
    """Integer variant of _clamp."""
    return int(_clamp(float(value), float(lo), float(hi), name))


@dataclass
class BotConfig:
    """Central configuration object for all bot modules.

    Construct via ``BotConfig.from_env()`` to load values from environment
    variables and an optional ``.env`` file.
    """

    # -- PolyQuantix Signal API --
    pq_api_key: str = ""
    pq_api_url: str = "https://api.polyquantix.com"

    # -- Polymarket credentials --
    pm_private_key: str = ""
    pm_api_key: str = ""
    pm_api_secret: str = ""
    pm_passphrase: str = ""
    pm_funder: str = ""
    pm_proxy_url: str = ""

    # -- Polygon RPC (configurable, no hard-coded URL) --
    pm_rpc_url: str = "https://polygon-bor-rpc.publicnode.com"

    # -- Trading --
    trade_amount_usd: float = 5.0
    auto_trade: bool = False

    # -- Safety limits --
    max_position_usd: float = 50.0
    max_daily_loss_usd: float = 25.0
    max_hourly_loss_usd: float = 15.0
    max_consecutive_losses: int = 5
    max_open_positions: int = 10
    max_drawdown_usd: float = 100.0

    # -- Polling --
    poll_interval_sec: int = 5
    history_check_interval_sec: int = 60

    # -- Logging --
    log_level: str = "INFO"

    # -- Data directory --
    data_dir: str = "data"

    # -- Multiple API keys (comma-separated) --
    pq_api_keys: List[str] = field(default_factory=list)

    # -----------------------------------------------------------------------
    # Construction
    # -----------------------------------------------------------------------

    @classmethod
    def from_env(cls, env_path: str = ".env") -> "BotConfig":
        """Build a ``BotConfig`` from environment variables and an optional .env file.

        Args:
            env_path: Path to a dotenv file.  Ignored if it does not exist.

        Returns:
            A validated ``BotConfig`` instance.
        """
        if Path(env_path).exists():
            load_dotenv(env_path)

        cfg = cls(
            pq_api_key=os.getenv("PQ_API_KEY", ""),
            pq_api_url=os.getenv("PQ_API_URL", "https://api.polyquantix.com"),
            pm_private_key=os.getenv("PM_PRIVATE_KEY", ""),
            pm_api_key=os.getenv("PM_API_KEY", ""),
            pm_api_secret=os.getenv("PM_API_SECRET", ""),
            pm_passphrase=os.getenv("PM_PASSPHRASE", ""),
            pm_funder=os.getenv("PM_FUNDER", ""),
            pm_proxy_url=os.getenv("PM_PROXY_URL", ""),
            pm_rpc_url=os.getenv("PM_RPC_URL", "https://polygon-bor-rpc.publicnode.com"),
            trade_amount_usd=float(os.getenv("TRADE_AMOUNT_USD", "5.0")),
            auto_trade=os.getenv("AUTO_TRADE", "false").lower() in ("true", "1", "yes"),
            max_position_usd=float(os.getenv("MAX_POSITION_USD", "50.0")),
            max_daily_loss_usd=float(os.getenv("MAX_DAILY_LOSS_USD", "25.0")),
            max_hourly_loss_usd=float(os.getenv("MAX_HOURLY_LOSS_USD", "15.0")),
            max_consecutive_losses=int(os.getenv("MAX_CONSECUTIVE_LOSSES", "5")),
            max_open_positions=int(os.getenv("MAX_OPEN_POSITIONS", "10")),
            max_drawdown_usd=float(os.getenv("MAX_DRAWDOWN_USD", "100.0")),
            poll_interval_sec=int(os.getenv("POLL_INTERVAL_SEC", "5")),
            history_check_interval_sec=int(os.getenv("HISTORY_CHECK_INTERVAL_SEC", "60")),
            log_level=os.getenv("LOG_LEVEL", "INFO").upper(),
            data_dir=os.getenv("DATA_DIR", "data"),
        )

        # Support multiple API keys (comma-separated).
        raw_keys = os.getenv("PQ_API_KEYS", "")
        if raw_keys:
            cfg.pq_api_keys = [k.strip() for k in raw_keys.split(",") if k.strip()]
        elif cfg.pq_api_key:
            cfg.pq_api_keys = [cfg.pq_api_key]

        # Apply bounds.
        cfg._apply_bounds()

        return cfg

    # -----------------------------------------------------------------------
    # Validation
    # -----------------------------------------------------------------------

    def _apply_bounds(self) -> None:
        """Clamp numeric fields to safe min/max ranges in-place."""
        self.trade_amount_usd = _clamp(self.trade_amount_usd, 0.01, 10_000.0, "trade_amount_usd")
        self.max_position_usd = _clamp(self.max_position_usd, 0.01, 100_000.0, "max_position_usd")
        self.max_daily_loss_usd = _clamp(self.max_daily_loss_usd, 0.01, 100_000.0, "max_daily_loss_usd")
        self.max_hourly_loss_usd = _clamp(self.max_hourly_loss_usd, 0.01, 50_000.0, "max_hourly_loss_usd")
        self.max_consecutive_losses = _clamp_int(self.max_consecutive_losses, 1, 100, "max_consecutive_losses")
        self.max_open_positions = _clamp_int(self.max_open_positions, 1, 500, "max_open_positions")
        self.max_drawdown_usd = _clamp(self.max_drawdown_usd, 0.01, 1_000_000.0, "max_drawdown_usd")
        self.poll_interval_sec = _clamp_int(self.poll_interval_sec, 1, 3600, "poll_interval_sec")
        self.history_check_interval_sec = _clamp_int(self.history_check_interval_sec, 5, 86400, "history_check_interval_sec")

    def validate(self) -> List[str]:
        """Run comprehensive sanity checks and return a list of warning strings.

        An empty list means the configuration is fully valid.
        """
        warnings: List[str] = []

        # API URL validation.
        if not _URL_RE.match(self.pq_api_url):
            warnings.append(f"pq_api_url '{self.pq_api_url}' does not look like a valid HTTP(S) URL")

        if self.pm_rpc_url and not _URL_RE.match(self.pm_rpc_url):
            warnings.append(f"pm_rpc_url '{self.pm_rpc_url}' does not look like a valid HTTP(S) URL")

        # Credential checks.
        if not self.pq_api_keys:
            warnings.append("No PQ API keys configured — signal fetching will fail")

        if self.auto_trade and not self.has_pm_credentials:
            warnings.append("auto_trade is enabled but Polymarket credentials are missing")

        # Logical consistency.
        if self.trade_amount_usd > self.max_position_usd:
            warnings.append(
                f"trade_amount_usd (${self.trade_amount_usd:.2f}) exceeds "
                f"max_position_usd (${self.max_position_usd:.2f})"
            )

        if self.max_hourly_loss_usd > self.max_daily_loss_usd:
            warnings.append(
                f"max_hourly_loss_usd (${self.max_hourly_loss_usd:.2f}) exceeds "
                f"max_daily_loss_usd (${self.max_daily_loss_usd:.2f})"
            )

        if self.max_daily_loss_usd > self.max_drawdown_usd:
            warnings.append(
                f"max_daily_loss_usd (${self.max_daily_loss_usd:.2f}) exceeds "
                f"max_drawdown_usd (${self.max_drawdown_usd:.2f})"
            )

        # Log level.
        valid_levels = {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}
        if self.log_level not in valid_levels:
            warnings.append(f"log_level '{self.log_level}' is not a standard Python level")

        return warnings

    # -----------------------------------------------------------------------
    # Helpers
    # -----------------------------------------------------------------------

    @property
    def has_pm_credentials(self) -> bool:
        """Return True if all four Polymarket credential fields are populated."""
        return bool(
            self.pm_private_key
            and self.pm_api_key
            and self.pm_api_secret
            and self.pm_passphrase
        )

    def ensure_data_dir(self) -> Path:
        """Create the data directory if needed and verify write permissions.

        Returns:
            The resolved ``Path`` to the data directory.

        Raises:
            PermissionError: If the directory is not writable.
        """
        p = Path(self.data_dir)
        p.mkdir(parents=True, exist_ok=True)

        # Verify write access.
        test_file = p / ".write_test"
        try:
            test_file.write_text("ok")
            test_file.unlink()
        except OSError as exc:
            raise PermissionError(f"Data directory '{p}' is not writable: {exc}") from exc

        return p

    def to_safe_dict(self) -> dict:
        """Return a dict representation with secrets redacted.

        Suitable for logging, health endpoints, and debugging.
        """
        result: dict = {}
        for key, value in self.__dict__.items():
            if key.startswith("_"):
                continue
            if key in _SECRET_FIELDS:
                if isinstance(value, list):
                    result[key] = [f"{v[:4]}****" if len(v) > 4 else "****" for v in value]
                elif isinstance(value, str) and value:
                    result[key] = f"{value[:4]}****"
                else:
                    result[key] = "****"
            else:
                result[key] = value
        return result
