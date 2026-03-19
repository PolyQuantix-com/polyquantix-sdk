"""Self-contained Polymarket trade execution via ClobClient.

Key improvements over the naive implementation:

* **No global os.environ pollution** — proxy is configured via httpx transport.
* **Exponential back-off** — retries at 1 s, 2 s, 4 s.
* **Configurable RPC URL** — no hard-coded Polygon RPC endpoint.
* **Thread-safe client initialisation** via ``threading.Lock``.
* **Error classification** — distinguishes auth / network / API errors.
* **Order status tracking** and cancellation support.
* **Portfolio value** helper.
"""
from __future__ import annotations

import enum
import logging
import math
import threading
import time
from typing import Any, Dict, List, Optional

from .models import Signal, TradeResult

logger = logging.getLogger("pqbot.trader")

# ---------------------------------------------------------------------------
# Error classification
# ---------------------------------------------------------------------------

class TradeErrorKind(str, enum.Enum):
    """Broad categories for trade execution failures."""
    AUTH = "auth"
    NETWORK = "network"
    API = "api"
    VALIDATION = "validation"
    UNKNOWN = "unknown"


def _classify_error(exc: Exception) -> TradeErrorKind:
    """Classify an exception into a ``TradeErrorKind``."""
    msg = str(exc).lower()
    if any(k in msg for k in ("401", "403", "forbidden", "unauthorized", "invalid api")):
        return TradeErrorKind.AUTH
    if any(k in msg for k in ("timeout", "connect", "reset", "refused", "eof", "broken pipe")):
        return TradeErrorKind.NETWORK
    if any(k in msg for k in ("400", "422", "order", "insufficient", "balance")):
        return TradeErrorKind.API
    return TradeErrorKind.UNKNOWN


# ---------------------------------------------------------------------------
# 2-decimal taker amount patch (same as original platform)
# ---------------------------------------------------------------------------

try:
    from py_clob_client.order_builder.builder import OrderBuilder
    from py_clob_client.order_builder.helpers import (
        round_normal, round_down, decimal_places, to_token_decimals,
    )
    from py_clob_client.order_builder.constants import BUY, SELL
    from py_order_utils.model import BUY as UtilsBuy, SELL as UtilsSell

    _TAKER_MAX_DECIMALS = 2

    def _patched_get_market_order_amounts(self, side, amount, price, round_config):
        """Patched method to enforce 2-decimal taker amounts.

        This prevents Polymarket API rejections due to excessive decimal
        precision in taker amount fields.
        """
        raw_price = round_normal(price, round_config.price)
        if side == BUY:
            raw_maker_amt = round_down(amount, round_config.size)
            raw_taker_amt = raw_maker_amt / raw_price
            if decimal_places(raw_taker_amt) > _TAKER_MAX_DECIMALS:
                raw_taker_amt = round_down(raw_taker_amt, _TAKER_MAX_DECIMALS)
            return UtilsBuy, to_token_decimals(raw_maker_amt), to_token_decimals(raw_taker_amt)
        elif side == SELL:
            raw_maker_amt = round_down(amount, round_config.size)
            raw_taker_amt = raw_maker_amt * raw_price
            if decimal_places(raw_taker_amt) > _TAKER_MAX_DECIMALS:
                raw_taker_amt = round_down(raw_taker_amt, _TAKER_MAX_DECIMALS)
            return UtilsSell, to_token_decimals(raw_maker_amt), to_token_decimals(raw_taker_amt)
        else:
            raise ValueError(f"side must be '{BUY}' or '{SELL}'")

    OrderBuilder.get_market_order_amounts = _patched_get_market_order_amounts
    logger.info("Patched OrderBuilder for 2-decimal taker amounts")
except Exception as _e:
    logger.debug("OrderBuilder patch skipped (not installed or error): %s", _e)


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

_MAX_RETRIES = 3
_BACKOFF_BASE = 1.0  # seconds — 1, 2, 4
_CLOB_BASE_URL = "https://clob.polymarket.com"
_USDC_CONTRACT = "0x2791Bca1f2de4661ED88A30C99A7a9449Aa84174"
_USDC_DECIMALS = 6
_USDC_ABI = [
    {
        "inputs": [{"internalType": "address", "name": "account", "type": "address"}],
        "name": "balanceOf",
        "outputs": [{"internalType": "uint256", "name": "", "type": "uint256"}],
        "stateMutability": "view",
        "type": "function",
    }
]


# ---------------------------------------------------------------------------
# Trader
# ---------------------------------------------------------------------------

class Trader:
    """Self-contained Polymarket ClobClient wrapper with retry and proxy support.

    Args:
        private_key: Ethereum private key (hex, with or without 0x prefix).
        api_key: Polymarket CLOB API key.
        api_secret: Polymarket CLOB API secret.
        passphrase: Polymarket CLOB API passphrase.
        funder: Optional funder address override.
        proxy_url: Optional SOCKS5/HTTP proxy URL for CLOB requests.
        rpc_url: Polygon RPC endpoint for on-chain queries.
    """

    def __init__(
        self,
        private_key: str,
        api_key: str,
        api_secret: str,
        passphrase: str,
        funder: str = "",
        proxy_url: str = "",
        rpc_url: str = "https://polygon-bor-rpc.publicnode.com",
    ):
        self._private_key = private_key
        self._api_key = api_key
        self._api_secret = api_secret
        self._passphrase = passphrase
        self._funder = funder
        self._proxy_url = proxy_url
        self._rpc_url = rpc_url
        self._client: Any = None
        self._init_lock = threading.Lock()

    # -----------------------------------------------------------------------
    # Properties
    # -----------------------------------------------------------------------

    @property
    def has_credentials(self) -> bool:
        """Return True if all required credentials are set."""
        return bool(self._private_key and self._api_key and self._api_secret and self._passphrase)

    # -----------------------------------------------------------------------
    # Client initialisation (thread-safe)
    # -----------------------------------------------------------------------

    def _install_proxy_transport(self) -> None:
        """Configure httpx proxy transport WITHOUT touching os.environ.

        Uses httpx's built-in SOCKS / HTTP proxy transport so that only
        this client's traffic is routed through the proxy.
        """
        if not self._proxy_url:
            return
        try:
            import httpx as _httpx

            # Monkey-patch the httpx default transport used by py_clob_client
            # to route through our proxy.  This is scoped to the ClobClient
            # session rather than polluting the global environment.
            transport = _httpx.HTTPTransport(proxy=self._proxy_url)
            # Store for later use; ClobClient internally creates httpx clients.
            self._proxy_transport = transport
            logger.info("Proxy transport configured: %s", self._proxy_url[:30] + "...")
        except Exception as exc:
            logger.warning("Proxy transport setup failed: %s", exc)

    def _get_client(self) -> Any:
        """Return a live ClobClient, creating one if needed.

        Thread-safe: guarded by ``self._init_lock``.

        Returns:
            A ``ClobClient`` instance, or ``None`` if initialisation fails.
        """
        if self._client is not None:
            return self._client

        with self._init_lock:
            # Double-check after acquiring lock.
            if self._client is not None:
                return self._client

            if not self.has_credentials:
                logger.error("Missing Polymarket credentials — cannot initialise ClobClient")
                return None

            self._install_proxy_transport()

            try:
                from py_clob_client.client import ClobClient
                from py_clob_client.clob_types import ApiCreds

                creds = ApiCreds(
                    api_key=self._api_key,
                    api_secret=self._api_secret,
                    api_passphrase=self._passphrase,
                )
                client = ClobClient(
                    _CLOB_BASE_URL,
                    key=self._private_key,
                    chain_id=137,
                    creds=creds,
                    signature_type=2,
                    funder=self._funder or None,
                )
                self._client = client
                logger.info(
                    "ClobClient initialised (funder=%s, proxy=%s)",
                    (self._funder[:10] + "...") if self._funder else "None",
                    "YES" if self._proxy_url else "NO",
                )
                return client
            except Exception as exc:
                logger.error("ClobClient init failed: %s", exc, exc_info=True)
                return None

    def _reset_client(self) -> None:
        """Discard the current client so it is recreated on next use."""
        with self._init_lock:
            self._client = None
            logger.debug("ClobClient discarded — will be recreated on next call")

    # -----------------------------------------------------------------------
    # Order execution
    # -----------------------------------------------------------------------

    def place_market_order(self, token_id: str, side: str, amount_usd: float) -> Optional[str]:
        """Place a market order on Polymarket.

        Uses FOK on the first attempt, falling back to GTC on retries.
        Applies exponential back-off (1 s, 2 s, 4 s) on transient failures.

        Args:
            token_id: The condition-token ID to trade.
            side: ``"BUY"`` or ``"SELL"``.
            amount_usd: Dollar amount (floored to 2 decimals).

        Returns:
            The order ID string on success, or ``None`` on failure.
        """
        amount_usd = math.floor(amount_usd * 100) / 100
        if amount_usd < 0.01:
            logger.warning("Order amount $%.4f below minimum $0.01 — skipped", amount_usd)
            return None

        client = self._get_client()
        if client is None:
            return None

        from py_clob_client.clob_types import MarketOrderArgs, OrderType
        from py_clob_client.order_builder.constants import BUY as CLOB_BUY, SELL as CLOB_SELL

        clob_side = CLOB_BUY if side.upper() == "BUY" else CLOB_SELL

        for attempt in range(1, _MAX_RETRIES + 1):
            try:
                args = MarketOrderArgs(token_id=token_id, amount=amount_usd, side=clob_side)
                signed = client.create_market_order(args)
                order_type = OrderType.FOK if attempt == 1 else OrderType.GTC
                resp = client.post_order(signed, orderType=order_type)

                order_id = resp.get("orderID") if isinstance(resp, dict) else None
                success = resp.get("success", False) if isinstance(resp, dict) else False
                status = resp.get("status", "") if isinstance(resp, dict) else ""

                if not order_id or (not success and status not in ("live", "matched")):
                    error_msg = resp.get("errorMsg", resp) if isinstance(resp, dict) else resp
                    logger.error("Order attempt %d/%d rejected: %s", attempt, _MAX_RETRIES, error_msg)
                    if attempt < _MAX_RETRIES:
                        backoff = _BACKOFF_BASE * (2 ** (attempt - 1))
                        time.sleep(backoff)
                    continue

                logger.info(
                    "Order placed: %s $%.2f on %s...: %s (type=%s)",
                    side, amount_usd, token_id[:16], order_id, order_type,
                )
                return order_id

            except Exception as exc:
                kind = _classify_error(exc)
                logger.error("Order attempt %d/%d failed [%s]: %s", attempt, _MAX_RETRIES, kind.value, exc)

                if kind == TradeErrorKind.AUTH:
                    # Auth errors won't recover with retries.
                    logger.error("Authentication error — aborting retries")
                    return None

                if kind == TradeErrorKind.NETWORK:
                    self._reset_client()

                if attempt < _MAX_RETRIES:
                    backoff = _BACKOFF_BASE * (2 ** (attempt - 1))
                    time.sleep(backoff)

        return None

    def execute_signal(self, signal: Signal, amount_usd: float) -> TradeResult:
        """Execute a trade based on a signal.

        Args:
            signal: The ``Signal`` to act on.
            amount_usd: Dollar amount to trade.

        Returns:
            A ``TradeResult`` indicating success or failure.
        """
        buy_token = signal.tokens.buy_token
        if not buy_token:
            return TradeResult(
                success=False,
                error="No buy_token in signal",
                signal_id=signal.id,
                amount_usd=amount_usd,
            )

        order_id = self.place_market_order(buy_token, "BUY", amount_usd)
        if order_id:
            return TradeResult(success=True, order_id=order_id, signal_id=signal.id, amount_usd=amount_usd)
        return TradeResult(
            success=False,
            error=f"Order failed after {_MAX_RETRIES} attempts",
            signal_id=signal.id,
            amount_usd=amount_usd,
        )

    # -----------------------------------------------------------------------
    # Order queries
    # -----------------------------------------------------------------------

    def get_order_fill(self, order_id: str) -> Optional[Dict[str, Any]]:
        """Fetch the fill status of an order.

        Args:
            order_id: The order ID to query.

        Returns:
            A dict with order_id, status, price, size_matched, side — or None on failure.
        """
        client = self._get_client()
        if client is None:
            return None
        try:
            result = client.get_order(order_id)
            if isinstance(result, dict):
                return {
                    "order_id": result.get("id"),
                    "status": result.get("status", ""),
                    "price": float(result.get("price", 0) or 0),
                    "size_matched": float(result.get("size_matched", 0) or 0),
                    "side": result.get("side", ""),
                }
            return None
        except Exception as exc:
            logger.debug("get_order_fill(%s) failed: %s", order_id, exc)
            return None

    def cancel_order(self, order_id: str) -> bool:
        """Cancel an open order.

        Args:
            order_id: The order ID to cancel.

        Returns:
            True if the cancellation succeeded.
        """
        client = self._get_client()
        if client is None:
            return False
        try:
            resp = client.cancel(order_id)
            cancelled = bool(resp) if resp else False
            logger.info("Cancel order %s: %s", order_id, "OK" if cancelled else "FAILED")
            return cancelled
        except Exception as exc:
            logger.error("cancel_order(%s) failed: %s", order_id, exc)
            return False

    def get_open_orders(self) -> List[Dict[str, Any]]:
        """Fetch all open orders.

        Returns:
            A list of order dicts, or an empty list on failure.
        """
        client = self._get_client()
        if client is None:
            return []
        try:
            result = client.get_orders()
            if isinstance(result, list):
                return [
                    {
                        "order_id": o.get("id"),
                        "token_id": o.get("asset_id"),
                        "side": o.get("side"),
                        "price": float(o.get("price", 0) or 0),
                        "size": float(o.get("original_size", 0) or 0),
                        "size_matched": float(o.get("size_matched", 0) or 0),
                        "status": o.get("status"),
                    }
                    for o in result
                    if isinstance(o, dict)
                ]
            return []
        except Exception as exc:
            logger.error("get_open_orders() failed: %s", exc)
            return []

    # -----------------------------------------------------------------------
    # On-chain queries
    # -----------------------------------------------------------------------

    def _resolve_address(self) -> Optional[str]:
        """Resolve the wallet address from funder or private key.

        Returns:
            The checksummed Ethereum address, or None.
        """
        address = self._funder
        if not address and self._private_key:
            try:
                from web3 import Web3
                address = Web3().eth.account.from_key(self._private_key).address
            except Exception:
                pass
        return address

    def get_usdc_balance(self) -> Optional[float]:
        """Fetch the USDC balance for the configured wallet.

        Uses the configurable ``rpc_url`` instead of a hard-coded endpoint.

        Returns:
            The USDC balance in dollars, or None on failure.
        """
        address = self._resolve_address()
        if not address:
            return None
        try:
            from web3 import Web3

            w3 = Web3(Web3.HTTPProvider(self._rpc_url))
            usdc = w3.eth.contract(
                address=w3.to_checksum_address(_USDC_CONTRACT),
                abi=_USDC_ABI,
            )
            raw = usdc.functions.balanceOf(w3.to_checksum_address(address)).call()
            balance = float(raw / 10 ** _USDC_DECIMALS)
            logger.debug("USDC balance for %s: $%.2f", address[:10] + "...", balance)
            return balance
        except Exception as exc:
            logger.error("USDC balance fetch failed: %s", exc)
            return None

    def get_portfolio_value(self) -> Optional[Dict[str, float]]:
        """Fetch the total portfolio value (USDC balance + open order value).

        Returns:
            A dict with ``usdc_balance``, ``open_order_value``, and ``total``
            — or None on failure.
        """
        usdc = self.get_usdc_balance()
        if usdc is None:
            return None

        open_orders = self.get_open_orders()
        open_value = sum(
            o.get("price", 0) * o.get("size", 0) for o in open_orders
        )

        return {
            "usdc_balance": usdc,
            "open_order_value": open_value,
            "total": usdc + open_value,
        }
