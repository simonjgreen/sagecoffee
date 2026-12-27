"""WebSocket client for Breville/Sage appliance state streaming."""

import asyncio
import json
import random
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable
from contextlib import aclosing
from typing import Any

import httpx
import websockets
from websockets.asyncio.client import ClientConnection
from websockets.exceptions import InvalidHandshake, InvalidStatus

from sagecoffee.logging import get_logger, redact_dict
from sagecoffee.models import (
    AddApplianceMessage,
    DeviceState,
    PingMessage,
    StateReport,
)

logger = get_logger("ws_client")

# WebSocket endpoint
WS_URL = "wss://iot-api-ws.breville.com/applianceProxy"
WS_ORIGIN = "https://iot-api-ws.breville.com"

# Keepalive settings
PING_INTERVAL = 30  # seconds
PING_TIMEOUT = 10  # seconds

# Reconnect settings
RECONNECT_BASE_DELAY = 1  # seconds
RECONNECT_MAX_DELAY = 30  # seconds
RECONNECT_JITTER = 0.5  # fraction of delay to add as jitter


class StreamAuthenticationError(ValueError):
    """The state stream cannot recover without valid credentials."""


class _SubscriptionRejectedError(Exception):
    """The server rejected the handshake or a subscription."""


SubscriptionLoader = Callable[[], Awaitable[list[tuple[str, str, str]]]]


class BrevilleWsClient:
    """
    WebSocket client for streaming appliance state updates.

    Handles connection, keepalive, and automatic reconnection.
    """

    def __init__(
        self,
        get_id_token: Callable[[], Awaitable[str]],
        refresh_token_callback: Callable[[], Awaitable[object]] | None = None,
        on_state: Callable[[DeviceState], None] | None = None,
        on_raw_message: Callable[[dict[str, Any]], None] | None = None,
        ping_interval: float = PING_INTERVAL,
        ssl_context: Any | None = None,
        on_connection_change: Callable[[bool], None] | None = None,
    ):
        """
        Initialize the WebSocket client.

        Args:
            get_id_token: Async callable that returns the current id_token
            refresh_token_callback: Async callable to refresh tokens
            on_state: Callback for state updates
            on_raw_message: Callback for all messages
            ping_interval: Seconds between ping messages
            ssl_context: Optional pre-configured SSL context
            on_connection_change: Synchronous observer of stream connection changes
        """
        self._get_id_token = get_id_token
        self._refresh_callback = refresh_token_callback
        self._on_state = on_state
        self._on_raw_message = on_raw_message
        self._ping_interval = ping_interval
        self._ssl_context = ssl_context
        self._on_connection_change = on_connection_change
        self._connected: bool | None = None
        self.connection_generation = 0
        self._load_subscriptions: SubscriptionLoader | None = None
        self._rejected = False
        self._stop = asyncio.Event()

        self._ws: ClientConnection | None = None
        self._running = False
        self._reconnect_delay = RECONNECT_BASE_DELAY

        # State cache per serial number
        self._state_cache: dict[str, DeviceState] = {}
        self._current_serials: set[str] = set()
        self._state_updated = asyncio.Event()

        # Registered appliances
        self._appliances: list[tuple[str, str, str]] = []  # (serial, app, model)

        # Tasks
        self._ping_task: asyncio.Task[None] | None = None

    @property
    def is_connected(self) -> bool:
        """Check if WebSocket is connected."""
        return bool(self._connected and self._ws and self._ws.state.name == "OPEN")

    def _set_connected(self, connected: bool) -> None:
        """Notify once per transition, including the first unsuccessful attempt."""
        if self._connected == connected:
            return
        self._connected = connected
        self.connection_generation += 1
        self._state_updated.set()
        self._current_serials.clear()
        if self._on_connection_change:
            try:
                self._on_connection_change(connected)
            except Exception:
                logger.exception("Connection observer failed")

    def set_subscription_loader(self, loader: SubscriptionLoader) -> None:
        """Load registrations on first connect and reuse them during recovery."""
        if self._running or self._ws:
            raise RuntimeError("A state stream is already open")
        self._load_subscriptions = loader

    @property
    def is_listening(self) -> bool:
        """Whether a consumer is reading reports, including during recovery."""
        return self._running

    async def wait_for_state(
        self, serial: str, after: DeviceState | None = None, *, generation: int | None = None
    ) -> DeviceState:
        """Wait for a report from the current connection without a second reader."""
        while True:
            if generation is not None and generation != self.connection_generation:
                raise ConnectionError("State stream changed")
            if self.is_connected and serial in self._current_serials:
                state = self._state_cache[serial]
                if state is not after:
                    return state
            self._state_updated.clear()
            await self._state_updated.wait()

    def get_last_state(self, serial: str | None = None) -> DeviceState | None:
        """
        Get the last known state for an appliance.

        Args:
            serial: Appliance serial number (or None for first appliance)

        Returns:
            Last known DeviceState, or None if no state received
        """
        if serial:
            return self._state_cache.get(serial)

        # Return first available state
        if self._state_cache:
            return next(iter(self._state_cache.values()))
        return None

    def get_all_states(self) -> dict[str, DeviceState]:
        """Get all cached appliance states."""
        return dict(self._state_cache)

    async def _connect(self) -> None:
        """Open the socket and send all registrations before reporting success."""
        if self._load_subscriptions:
            subscriptions = await self._load_subscriptions()
            if self._stop.is_set():
                return
            self._appliances = subscriptions
            self._load_subscriptions = None

        try:
            id_token = await self._get_id_token()
        except ValueError as exc:
            raise StreamAuthenticationError("No usable ID token") from exc

        if self._stop.is_set():
            return
        options: dict[str, Any] = {}
        if self._ssl_context is not None:
            options["ssl"] = self._ssl_context
        try:
            # Protocol pings detect a broken transport even when appliances
            # are asleep. The application's JSON ping is a separate keepalive.
            self._ws = await websockets.connect(
                WS_URL,
                additional_headers={"sf-id-token": id_token, "Origin": WS_ORIGIN},
                ping_interval=self._ping_interval,
                ping_timeout=PING_TIMEOUT,
                max_queue=16,
                **options,
            )
        except InvalidStatus as exc:
            if exc.response.status_code in (401, 403):
                raise _SubscriptionRejectedError from exc
            raise

        if self._stop.is_set():
            await self._close_ws()
            return
        for serial, app, model in self._appliances:
            await self.add_appliance(serial, app, model)
            if self._stop.is_set():
                return
        self._reconnect_delay = RECONNECT_BASE_DELAY
        self._set_connected(True)

    async def add_appliance(
        self,
        serial: str,
        app: str = "sageCoffee",
        model: str = "BES995",
    ) -> None:
        """
        Register an appliance to receive state updates.

        Args:
            serial: Appliance serial number
            app: App identifier
            model: Appliance model
        """
        # Store for reconnection
        appliance = (serial, app, model)
        if appliance not in self._appliances:
            self._appliances.append(appliance)

        if not self._ws:
            logger.warning("Cannot add appliance: not connected")
            return

        message = AddApplianceMessage(
            serialNumber=serial,
            app=app,
            model=model,
        )

        payload = message.model_dump(by_alias=True)
        logger.debug("Sending addAppliance: %s", redact_dict(payload))

        await self._ws.send(json.dumps(payload))

    async def _send_ping(self) -> None:
        """Send a ping message."""
        if not self._ws:
            return

        message = PingMessage()
        await self._ws.send(json.dumps(message.model_dump()))
        logger.debug("Sent ping")

    async def _ping_loop(self) -> None:
        """Background task to send periodic pings."""
        while self._running and self._ws:
            try:
                await asyncio.sleep(self._ping_interval)
                if self._ws:
                    await self._send_ping()
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.warning("Ping error: %s", type(e).__name__)
                await self._close_ws()
                return

    def _handle_message(self, data: dict[str, Any]) -> None:
        """
        Handle a received message.

        Args:
            data: Parsed JSON message
        """
        # Call raw message callback
        if self._on_raw_message:
            self._on_raw_message(data)

        message_type = data.get("messageType")

        if message_type == "pong":
            logger.debug("Received pong")
            return

        if message_type == "stateReport":
            try:
                report = StateReport.model_validate(data)
                if not report.serial_number or not isinstance(report.data.get("reported"), dict):
                    logger.warning("Ignoring stateReport without a serial or reported object")
                    return
                state = DeviceState.from_state_report(report)
                self._rejected = False

                previous = self._state_cache.get(report.serial_number)
                if (
                    report.serial_number in self._current_serials
                    and previous is not None
                    and previous.version is not None
                    and state.version is not None
                    and state.version < previous.version
                ):
                    return

                # Update cache
                self._state_cache[report.serial_number] = state
                self._current_serials.add(report.serial_number)
                self._state_updated.set()

                logger.debug(
                    "State update for %s: %s",
                    report.serial_number,
                    state.reported_state,
                )

                # Call state callback
                if self._on_state:
                    self._on_state(state)

            except Exception as e:
                logger.warning("Failed to parse stateReport: %s", type(e).__name__)
            return

        # Check for forbidden/error messages
        if data.get("message") == "Forbidden":
            logger.warning("Server rejected the stream subscription")
            # Will be handled by the listen loop
            return

        logger.debug("Unknown message type: %s", message_type)

    async def _receive_loop(self) -> AsyncIterator[dict[str, Any]]:
        """
        Receive messages from the WebSocket.

        Yields:
            Parsed JSON messages
        """
        if not self._ws:
            return

        async for message in self._ws:
            try:
                data = json.loads(message)
            except (json.JSONDecodeError, UnicodeDecodeError):
                logger.warning("Ignoring invalid JSON message")
                continue
            if not isinstance(data, dict):
                continue
            self._handle_message(data)
            if data.get("message") == "Forbidden":
                raise _SubscriptionRejectedError
            yield data

    def _check_auth(self, exc: Exception, *, retry: bool) -> None:
        """Allow one token refresh after a rejected handshake or subscription."""
        if isinstance(exc, _SubscriptionRejectedError):
            if not retry or self._rejected or not self._refresh_callback:
                raise StreamAuthenticationError("Stream rejected the ID token") from exc
            self._rejected = True
        if isinstance(exc, httpx.HTTPStatusError):
            status = exc.response.status_code
            if status in (401, 403) or (status == 400 and exc.request.url.path == "/oauth/token"):
                raise StreamAuthenticationError("Stream token request rejected") from exc

    def _retryable(self, exc: Exception, *, retry: bool = True) -> bool:
        """Raise on rejected credentials and retry only transient failures."""
        self._check_auth(exc, retry=retry)
        if not retry:
            return False
        if isinstance(exc, _SubscriptionRejectedError):
            return True
        if isinstance(exc, httpx.HTTPStatusError):
            status = exc.response.status_code
            return status in (408, 429) or status >= 500
        if isinstance(exc, InvalidStatus):
            return exc.response.status_code in (408, 429) or exc.response.status_code >= 500
        if isinstance(exc, InvalidHandshake):
            return isinstance(exc.__cause__, EOFError)
        return isinstance(exc, (OSError, httpx.TransportError, websockets.ConnectionClosed))

    async def _wait_before_retry(self, delay: float) -> None:
        """Allow disconnect() to interrupt even a long backoff promptly."""
        try:
            await asyncio.wait_for(self._stop.wait(), timeout=delay)
        except TimeoutError:
            pass

    async def _reconnect_with_backoff(self) -> None:
        """Retry until the socket and all registrations succeed, or the stream stops."""
        while self._running:
            delay = self._reconnect_delay
            await self._wait_before_retry(delay + random.uniform(0, RECONNECT_JITTER * delay))
            if not self._running:
                return
            self._reconnect_delay = min(delay * 2, RECONNECT_MAX_DELAY)
            try:
                if self._refresh_callback:
                    try:
                        await self._refresh_callback()
                    except ValueError as exc:
                        raise StreamAuthenticationError("No usable refresh token") from exc
                if not self._running:
                    return
                await self._connect()
                return
            except Exception as exc:
                await self._close_ws()
                if not self._retryable(exc):
                    raise
                logger.warning("Reconnect failed: %s", type(exc).__name__)

    async def connect(self) -> None:
        """Make one connection attempt. Use listen() for automatic recovery."""
        if self.is_connected:
            return
        self._stop.clear()
        try:
            await self._connect()
        except (Exception, asyncio.CancelledError) as exc:
            await self._close_ws()
            if isinstance(exc, Exception):
                self._check_auth(exc, retry=False)
            raise

    async def disconnect(self) -> None:
        """Stop automatic recovery, close the transport and forget cached state."""
        self._running = False
        self._stop.set()
        await self._cancel_ping_task()
        if self._ws is not None:
            await self._close_ws()
        self._state_cache.clear()
        self._appliances.clear()
        self._load_subscriptions = None
        self._rejected = False

    async def _cancel_ping_task(self) -> None:
        """Cancel and await the ping task if it exists."""
        if self._ping_task:
            self._ping_task.cancel()
            try:
                await self._ping_task
            except (asyncio.CancelledError, Exception):
                pass
            self._ping_task = None

    async def _close_ws(self) -> None:
        """Announce the loss before waiting for the transport to close."""
        ws, self._ws = self._ws, None
        self._set_connected(False)
        if ws is not None:
            try:
                await ws.close()
            except Exception:
                logger.debug("Error closing WebSocket", exc_info=True)

    async def listen(self, auto_reconnect: bool = True) -> AsyncGenerator[dict[str, Any], None]:
        """Yield messages and recover from transient startup or transport failures."""
        if self._running:
            raise RuntimeError("A listener is already running")
        self._running = True
        self._stop.clear()
        try:
            while self._running:
                try:
                    if self._ws is None:
                        await self._connect()
                    if not self._running:
                        break
                    self._ping_task = asyncio.create_task(self._ping_loop())
                    async for message in self._receive_loop():
                        yield message
                except websockets.ConnectionClosed:
                    pass
                except Exception as exc:
                    if not self._retryable(exc, retry=auto_reconnect):
                        raise
                    logger.warning("Stream interrupted: %s", type(exc).__name__)
                finally:
                    await self._cancel_ping_task()
                    await self._close_ws()

                if not auto_reconnect or not self._running:
                    break
                await self._reconnect_with_backoff()
        finally:
            self._running = False
            if self._ws is not None:
                await self._close_ws()

    async def listen_states(self, auto_reconnect: bool = True) -> AsyncGenerator[DeviceState, None]:
        """
        Listen for state updates only.

        Convenience method that yields only DeviceState objects.
        Reuses the DeviceState already parsed by _handle_message() to avoid
        double-parsing every stateReport.

        Args:
            auto_reconnect: Whether to automatically reconnect

        Yields:
            DeviceState objects
        """
        # Each parsed stateReport replaces the cached object, so an unchanged
        # object means this report failed to parse; don't re-yield the old state.
        last_yielded = self.get_all_states()
        async with aclosing(self.listen(auto_reconnect)) as messages:
            async for message in messages:
                if message.get("messageType") == "stateReport":
                    serial = message.get("serialNumber")
                    if not isinstance(serial, str):
                        continue
                    state = self._state_cache.get(serial)
                    if state is not None and state is not last_yielded.get(serial):
                        last_yielded[serial] = state
                        yield state

    async def send_raw(self, message: dict[str, Any]) -> None:
        """
        Send a raw message to the WebSocket.

        Args:
            message: Message to send as dictionary
        """
        if not self._ws:
            raise RuntimeError("Not connected")

        await self._ws.send(json.dumps(message))
        logger.debug("Sent raw message: %s", redact_dict(message))

    async def __aenter__(self) -> "BrevilleWsClient":
        """Async context manager entry."""
        await self.connect()
        return self

    async def __aexit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        """Async context manager exit."""
        await self.disconnect()
