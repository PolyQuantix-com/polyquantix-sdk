"""PolyQuantix Signal API REST client with retry, rate limiting, and async support.

Provides both synchronous (``SignalClient``) and asynchronous
(``AsyncSignalClient``) implementations with:

* Exponential back-off (3 retries: 1 s / 2 s / 4 s).
* Token-bucket rate limiting (configurable requests per second).
* Automatic connection re-creation after transport errors.
* Debug-level request / response logging.
* ``validate_key()`` with response parsing.
* ``get_server_time()`` for clock synchronisation.
"""
from __future__ import annotations

import logging
import threading
import time
from typing import Any, Dict, Optional

import httpx

from .models import Signal, SignalResponse, StrategyResponse

logger = logging.getLogger("pqbot.signals")

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

_DEFAULT_TIMEOUT = 10.0
_MAX_RETRIES = 3
_BACKOFF_BASE = 1.0  # seconds — retries at 1, 2, 4 s
_DEFAULT_MAX_RPS = 5.0  # max requests per second


# ---------------------------------------------------------------------------
# Simple token-bucket rate limiter
# ---------------------------------------------------------------------------

class _RateLimiter:
    """Thread-safe token-bucket rate limiter.

    Allows up to *max_rps* requests per second.  ``acquire()`` blocks until
    a token is available.
    """

    def __init__(self, max_rps: float = _DEFAULT_MAX_RPS):
        self._min_interval = 1.0 / max_rps if max_rps > 0 else 0.0
        self._last_request: float = 0.0
        self._lock = threading.Lock()

    def acquire(self) -> None:
        """Block until the next request is allowed."""
        with self._lock:
            now = time.monotonic()
            wait = self._min_interval - (now - self._last_request)
            if wait > 0:
                time.sleep(wait)
            self._last_request = time.monotonic()


# ---------------------------------------------------------------------------
# Retry helper
# ---------------------------------------------------------------------------

def _should_retry(exc: Exception) -> bool:
    """Return True if the exception is transient and worth retrying."""
    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.status_code in (429, 500, 502, 503, 504)
    return isinstance(exc, (httpx.ConnectError, httpx.ReadTimeout, httpx.WriteTimeout,
                            httpx.PoolTimeout, httpx.ConnectTimeout, OSError))


# ---------------------------------------------------------------------------
# Synchronous client
# ---------------------------------------------------------------------------

class SignalClient:
    """Synchronous REST client for the PolyQuantix Signal API.

    Features:
        * Automatic retry with exponential back-off on transient errors.
        * Token-bucket rate limiting.
        * Connection management — stale clients are discarded and recreated.
        * Debug-level logging of every request / response.

    Args:
        api_url: Base URL of the API (trailing slash is stripped).
        api_key: API key sent via ``X-API-Key`` header.
        timeout: HTTP timeout in seconds.
        max_rps: Maximum requests per second (rate-limit).
    """

    def __init__(
        self,
        api_url: str,
        api_key: str,
        timeout: float = _DEFAULT_TIMEOUT,
        max_rps: float = _DEFAULT_MAX_RPS,
    ):
        self._api_url = api_url.rstrip("/")
        self._api_key = api_key
        self._timeout = timeout
        self._client: Optional[httpx.Client] = None
        self._lock = threading.Lock()
        self._rate_limiter = _RateLimiter(max_rps)

    # -- connection management --

    def _get_client(self) -> httpx.Client:
        """Return a live ``httpx.Client``, creating one if needed.

        Thread-safe: uses a lock to prevent races during client creation.
        """
        with self._lock:
            if self._client is None or self._client.is_closed:
                self._client = httpx.Client(
                    base_url=self._api_url,
                    headers={"X-API-Key": self._api_key},
                    timeout=self._timeout,
                )
                logger.debug("Created new httpx.Client for %s", self._api_url)
            return self._client

    def _discard_client(self) -> None:
        """Close and discard the current client so the next call creates a fresh one."""
        with self._lock:
            if self._client and not self._client.is_closed:
                try:
                    self._client.close()
                except Exception:
                    pass
            self._client = None

    def close(self) -> None:
        """Explicitly close the underlying HTTP client."""
        self._discard_client()

    # -- core request method --

    def _request(self, method: str, path: str, params: Optional[Dict[str, Any]] = None) -> httpx.Response:
        """Execute an HTTP request with retry, rate limiting, and logging.

        Args:
            method: HTTP method (GET, POST, ...).
            path: URL path relative to base URL.
            params: Query parameters.

        Returns:
            The successful ``httpx.Response``.

        Raises:
            httpx.HTTPStatusError: If all retries are exhausted on a non-transient error.
            Exception: The last exception if all retries fail.
        """
        last_exc: Optional[Exception] = None

        for attempt in range(1, _MAX_RETRIES + 1):
            self._rate_limiter.acquire()

            try:
                client = self._get_client()
                logger.debug("Request [%d/%d] %s %s params=%s", attempt, _MAX_RETRIES, method, path, params)
                resp = client.request(method, path, params=params)
                logger.debug("Response %s %s -> %d (%d bytes)", method, path, resp.status_code, len(resp.content))
                resp.raise_for_status()
                return resp

            except Exception as exc:
                last_exc = exc
                if not _should_retry(exc) or attempt == _MAX_RETRIES:
                    logger.error("Request %s %s failed (attempt %d/%d): %s", method, path, attempt, _MAX_RETRIES, exc)
                    raise

                backoff = _BACKOFF_BASE * (2 ** (attempt - 1))
                logger.warning(
                    "Request %s %s failed (attempt %d/%d), retrying in %.1fs: %s",
                    method, path, attempt, _MAX_RETRIES, backoff, exc,
                )
                # Discard the client on connection-level errors.
                if isinstance(exc, (httpx.ConnectError, OSError)):
                    self._discard_client()
                time.sleep(backoff)

        # Should not be reached, but satisfies type checker.
        raise last_exc  # type: ignore[misc]

    # -- public API methods --

    def get_live_signals(self, asset: str = "", strategy_id: int = 0) -> SignalResponse:
        """Fetch currently live (open) signals.

        Args:
            asset: Optional filter by asset slug.
            strategy_id: Optional filter by strategy ID.

        Returns:
            A ``SignalResponse`` with matching signals, or an empty response on failure.
        """
        params: Dict[str, Any] = {}
        if asset:
            params["asset"] = asset
        if strategy_id:
            params["strategy_id"] = strategy_id
        try:
            resp = self._request("GET", "/api/v1/signals/live", params=params)
            return SignalResponse(**resp.json())
        except Exception as exc:
            logger.error("Failed to fetch live signals: %s", exc)
            return SignalResponse()

    def get_history(
        self,
        hours: int = 24,
        page: int = 1,
        per_page: int = 50,
        status: str = "",
        asset: str = "",
    ) -> SignalResponse:
        """Fetch historical (resolved) signals.

        Args:
            hours: Look-back window in hours.
            page: Pagination page number.
            per_page: Results per page.
            status: Optional status filter.
            asset: Optional asset filter.

        Returns:
            A ``SignalResponse`` with matching signals, or an empty response on failure.
        """
        params: Dict[str, Any] = {"hours": hours, "page": page, "per_page": per_page}
        if status:
            params["status"] = status
        if asset:
            params["asset"] = asset
        try:
            resp = self._request("GET", "/api/v1/signals/history", params=params)
            return SignalResponse(**resp.json())
        except Exception as exc:
            logger.error("Failed to fetch signal history: %s", exc)
            return SignalResponse()

    def get_strategies(self) -> StrategyResponse:
        """Fetch available strategies.

        Returns:
            A ``StrategyResponse``, or an empty response on failure.
        """
        try:
            resp = self._request("GET", "/api/v1/signals/strategies")
            return StrategyResponse(**resp.json())
        except Exception as exc:
            logger.error("Failed to fetch strategies: %s", exc)
            return StrategyResponse()

    def validate_key(self) -> bool:
        """Validate the API key by calling the strategies endpoint and parsing the response.

        Returns:
            True if the key is valid and the response is parseable.
        """
        try:
            resp = self._request("GET", "/api/v1/signals/strategies")
            data = resp.json()
            # A valid response must contain an 'items' list.
            if not isinstance(data, dict) or "items" not in data:
                logger.warning("API key validation: unexpected response shape: %s", type(data))
                return False
            logger.info("API key validated successfully (%d strategies available)", len(data["items"]))
            return True
        except Exception as exc:
            logger.error("API key validation failed: %s", exc)
            return False

    def get_server_time(self) -> Optional[float]:
        """Fetch the server timestamp for clock synchronisation.

        Returns:
            Server Unix timestamp as a float, or None if unavailable.
        """
        try:
            resp = self._request("GET", "/api/v1/time")
            data = resp.json()
            ts = data.get("timestamp") or data.get("time") or data.get("server_time")
            if ts is not None:
                return float(ts)
            return None
        except Exception:
            logger.debug("get_server_time() not available or failed")
            return None


# ---------------------------------------------------------------------------
# Asynchronous client
# ---------------------------------------------------------------------------

class AsyncSignalClient:
    """Asynchronous REST client for the PolyQuantix Signal API.

    Mirrors the ``SignalClient`` API but uses ``httpx.AsyncClient`` for use
    in asyncio event loops.

    Args:
        api_url: Base URL of the API.
        api_key: API key for authentication.
        timeout: HTTP request timeout in seconds.
        max_rps: Maximum requests per second.
    """

    def __init__(
        self,
        api_url: str,
        api_key: str,
        timeout: float = _DEFAULT_TIMEOUT,
        max_rps: float = _DEFAULT_MAX_RPS,
    ):
        self._api_url = api_url.rstrip("/")
        self._api_key = api_key
        self._timeout = timeout
        self._client: Optional[httpx.AsyncClient] = None
        self._min_interval = 1.0 / max_rps if max_rps > 0 else 0.0
        self._last_request: float = 0.0

    async def _get_client(self) -> httpx.AsyncClient:
        """Return a live async client, creating one if needed."""
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(
                base_url=self._api_url,
                headers={"X-API-Key": self._api_key},
                timeout=self._timeout,
            )
            logger.debug("Created new httpx.AsyncClient for %s", self._api_url)
        return self._client

    async def _discard_client(self) -> None:
        """Close and discard the current async client."""
        if self._client and not self._client.is_closed:
            try:
                await self._client.aclose()
            except Exception:
                pass
        self._client = None

    async def close(self) -> None:
        """Explicitly close the underlying async HTTP client."""
        await self._discard_client()

    async def _rate_limit(self) -> None:
        """Apply simple rate limiting via asyncio.sleep."""
        import asyncio
        now = time.monotonic()
        wait = self._min_interval - (now - self._last_request)
        if wait > 0:
            await asyncio.sleep(wait)
        self._last_request = time.monotonic()

    async def _request(self, method: str, path: str, params: Optional[Dict[str, Any]] = None) -> httpx.Response:
        """Execute an async HTTP request with retry and rate limiting.

        Args:
            method: HTTP method.
            path: URL path.
            params: Query parameters.

        Returns:
            The successful ``httpx.Response``.
        """
        import asyncio
        last_exc: Optional[Exception] = None

        for attempt in range(1, _MAX_RETRIES + 1):
            await self._rate_limit()
            try:
                client = await self._get_client()
                logger.debug("Async request [%d/%d] %s %s", attempt, _MAX_RETRIES, method, path)
                resp = await client.request(method, path, params=params)
                logger.debug("Async response %s %s -> %d", method, path, resp.status_code)
                resp.raise_for_status()
                return resp
            except Exception as exc:
                last_exc = exc
                if not _should_retry(exc) or attempt == _MAX_RETRIES:
                    raise
                backoff = _BACKOFF_BASE * (2 ** (attempt - 1))
                logger.warning("Async request %s %s retry %d in %.1fs: %s", method, path, attempt, backoff, exc)
                if isinstance(exc, (httpx.ConnectError, OSError)):
                    await self._discard_client()
                await asyncio.sleep(backoff)

        raise last_exc  # type: ignore[misc]

    async def get_live_signals(self, asset: str = "", strategy_id: int = 0) -> SignalResponse:
        """Fetch currently live signals (async).

        Args:
            asset: Optional asset filter.
            strategy_id: Optional strategy filter.

        Returns:
            A ``SignalResponse``.
        """
        params: Dict[str, Any] = {}
        if asset:
            params["asset"] = asset
        if strategy_id:
            params["strategy_id"] = strategy_id
        try:
            resp = await self._request("GET", "/api/v1/signals/live", params=params)
            return SignalResponse(**resp.json())
        except Exception as exc:
            logger.error("Async: failed to fetch live signals: %s", exc)
            return SignalResponse()

    async def get_history(
        self,
        hours: int = 24,
        page: int = 1,
        per_page: int = 50,
        status: str = "",
        asset: str = "",
    ) -> SignalResponse:
        """Fetch historical signals (async).

        Args:
            hours: Look-back window.
            page: Page number.
            per_page: Items per page.
            status: Optional status filter.
            asset: Optional asset filter.

        Returns:
            A ``SignalResponse``.
        """
        params: Dict[str, Any] = {"hours": hours, "page": page, "per_page": per_page}
        if status:
            params["status"] = status
        if asset:
            params["asset"] = asset
        try:
            resp = await self._request("GET", "/api/v1/signals/history", params=params)
            return SignalResponse(**resp.json())
        except Exception as exc:
            logger.error("Async: failed to fetch signal history: %s", exc)
            return SignalResponse()

    async def get_strategies(self) -> StrategyResponse:
        """Fetch available strategies (async).

        Returns:
            A ``StrategyResponse``.
        """
        try:
            resp = await self._request("GET", "/api/v1/signals/strategies")
            return StrategyResponse(**resp.json())
        except Exception as exc:
            logger.error("Async: failed to fetch strategies: %s", exc)
            return StrategyResponse()

    async def validate_key(self) -> bool:
        """Validate the API key asynchronously.

        Returns:
            True if the key is valid.
        """
        try:
            resp = await self._request("GET", "/api/v1/signals/strategies")
            data = resp.json()
            if not isinstance(data, dict) or "items" not in data:
                return False
            logger.info("Async: API key validated (%d strategies)", len(data["items"]))
            return True
        except Exception as exc:
            logger.error("Async: API key validation failed: %s", exc)
            return False

    async def get_server_time(self) -> Optional[float]:
        """Fetch server timestamp for clock sync (async).

        Returns:
            Server Unix timestamp or None.
        """
        try:
            resp = await self._request("GET", "/api/v1/time")
            data = resp.json()
            ts = data.get("timestamp") or data.get("time") or data.get("server_time")
            return float(ts) if ts is not None else None
        except Exception:
            logger.debug("Async: get_server_time() unavailable")
            return None
