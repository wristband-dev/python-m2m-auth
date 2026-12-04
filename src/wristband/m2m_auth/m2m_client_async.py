"""Asynchronous Wristband M2M authentication client."""

import asyncio
import logging
import time
from typing import Any

import httpx2

from .models import WristbandM2MAuthConfig
from .wristband_api_client import AsyncWristbandApiClient

logger = logging.getLogger(__name__)

_MAX_REFRESH_ATTEMPTS = 3
_RETRY_DELAY_SECONDS = 0.1  # 100 milliseconds before the first retry
_RETRY_DELAY_MULTIPLIER = 2  # Each retry waits twice as long as the one before
_FALLBACK_EXPIRATION_BUFFER_SECONDS = 60


class AsyncWristbandM2MAuthClient:
    """Asynchronous client for Wristband machine-to-machine authentication.

    Handles token acquisition, in-memory caching, automatic expiration-based refresh,
    and optional background refresh at a fixed interval.

    Usage::

        from wristband.m2m_auth import AsyncWristbandM2MAuthClient, WristbandM2MAuthConfig

        client = AsyncWristbandM2MAuthClient(
            WristbandM2MAuthConfig(
                client_id="your-client-id",
                client_secret="your-client-secret",
                wristband_application_vanity_domain="your-domain.wristband.dev",
            )
        )

        token = await client.get_token()
        client.clear_token()

    Can also be used as an async context manager::

        async with AsyncWristbandM2MAuthClient(config) as client:
            token = await client.get_token()
    """

    def __init__(self, config: WristbandM2MAuthConfig) -> None:
        self._config = config
        self._api_client = AsyncWristbandApiClient(config)
        self._lock = asyncio.Lock()

        self._cached_token: str = ""
        self._token_expiration: float = 0.0

        self._background_task: asyncio.Task[None] | None = None

    async def get_token(self) -> str:
        """Retrieve a valid access token, refreshing if expired or missing.

        Returns:
            A valid Bearer access token string.

        Raises:
            httpx2.HTTPStatusError: If the token request fails with a 4xx error, or with a 5xx error
                after all attempts are exhausted.
            httpx2.RequestError: If a network-level error occurs (e.g. a connection failure or timeout)
                and all attempts are exhausted.
        """
        await self._refresh_token()
        return self._cached_token

    def clear_token(self) -> None:
        """Clear the cached access token, forcing the next call to fetch a fresh one."""
        self._cached_token = ""  # nosec B105  # empty string to clear cache, not a password
        self._token_expiration = 0.0

    async def __aenter__(self) -> "AsyncWristbandM2MAuthClient":
        if self._config.background_token_refresh_interval is not None and self._background_task is None:
            self._background_task = asyncio.create_task(
                self._background_refresh_loop(self._config.background_token_refresh_interval)
            )
        return self

    async def __aexit__(self, *args: Any) -> None:
        if self._background_task is not None:
            self._background_task.cancel()
            try:
                await self._background_task
            except asyncio.CancelledError:
                pass
        await self._api_client.close()

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _is_token_valid(self) -> bool:
        return bool(self._cached_token) and time.monotonic() < self._token_expiration

    async def _refresh_token(self) -> None:
        # Fast path: token still valid, no lock needed
        if self._is_token_valid():
            return

        async with self._lock:
            # Double-checked locking: another coroutine may have refreshed already
            if self._is_token_valid():
                return

            last_exc: Exception | None = None
            delay_seconds = _RETRY_DELAY_SECONDS

            for attempt in range(1, _MAX_REFRESH_ATTEMPTS + 1):
                try:
                    token_response = await self._api_client.get_m2m_token()

                    # Apply expiration buffer with fallback if buffer >= expires_in
                    buffer = (
                        _FALLBACK_EXPIRATION_BUFFER_SECONDS
                        if token_response.expires_in <= self._config.token_expiration_buffer
                        else self._config.token_expiration_buffer
                    )
                    self._token_expiration = time.monotonic() + token_response.expires_in - buffer
                    self._cached_token = token_response.access_token
                    return

                except httpx2.HTTPStatusError as exc:
                    # Retry 5xx server errors. 4xx errors can't be fixed by a retry, so raise right away.
                    if exc.response.status_code < 500:
                        raise
                    last_exc = exc

                except httpx2.RequestError as exc:
                    # Retry network-level errors (e.g. connection failures and timeouts).
                    last_exc = exc

                if attempt < _MAX_REFRESH_ATTEMPTS:
                    await asyncio.sleep(delay_seconds)
                    delay_seconds *= _RETRY_DELAY_MULTIPLIER

            # All retries exhausted
            if last_exc is not None:
                raise last_exc

    async def _background_refresh_loop(self, interval_seconds: int) -> None:
        while True:
            await asyncio.sleep(interval_seconds)
            try:
                await self._refresh_token()
            except Exception as e:
                logger.debug("Background token refresh failed: %s", e)
