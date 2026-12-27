"""High-level client facade for Sage Coffee library."""

import asyncio
from collections.abc import AsyncGenerator, Callable
from contextlib import aclosing
from typing import Any

from sagecoffee.auth import AuthClient
from sagecoffee.capabilities import (
    RemoteWakeDisabledError,
    ReportUnavailableError,
    pending_change,
    remote_wake_permission,
)
from sagecoffee.http_api import DEFAULT_APP, BrevilleApiClient
from sagecoffee.logging import get_logger
from sagecoffee.models import Appliance, DeviceState, TokenSet
from sagecoffee.schedules import Schedule, edit_schedule, remove_one
from sagecoffee.store import ConfigStore
from sagecoffee.ws_client import BrevilleWsClient, StreamAuthenticationError

logger = get_logger("client")

SCHEDULE_REPORT_TIMEOUT = 15.0
REMOVAL_CONFIRM_TIMEOUT = 90.0


class TokenManager:
    """
    Manages OAuth tokens with automatic refresh.

    Provides thread-safe token access with refresh locking
    to prevent concurrent refresh stampedes.
    """

    def __init__(
        self,
        auth_client: AuthClient,
        initial_tokens: TokenSet | None = None,
        store: ConfigStore | None = None,
        skew_seconds: int = 60,
    ):
        """
        Initialize the token manager.

        Args:
            auth_client: AuthClient for refreshing tokens
            initial_tokens: Optional initial token set
            store: Optional ConfigStore to persist tokens
            skew_seconds: Refresh this many seconds before expiry
        """
        self._auth_client = auth_client
        self._tokens = initial_tokens
        self._store = store
        self._skew_seconds = skew_seconds
        self._lock = asyncio.Lock()

    @property
    def tokens(self) -> TokenSet | None:
        """Get the current token set."""
        return self._tokens

    @tokens.setter
    def tokens(self, value: TokenSet) -> None:
        """Set the token set and persist if store is configured."""
        self._tokens = value
        if self._store and value.refresh_token:
            self._store.save_token_set(value)

    def has_valid_tokens(self) -> bool:
        """Check if we have non-expired tokens."""
        if not self._tokens:
            return False
        return not self._tokens.is_expired(self._skew_seconds)

    async def get_id_token(self) -> str:
        """
        Get a valid id_token, refreshing if necessary.

        Returns:
            Valid id_token

        Raises:
            ValueError: If no tokens are available
        """
        async with self._lock:
            if not self._tokens:
                raise ValueError("No tokens available")

            if self._tokens.is_expired(self._skew_seconds):
                logger.debug("Token expired, refreshing")
                await self._refresh()

            if not self._tokens.id_token:
                raise ValueError("No id_token available after refresh")

            return self._tokens.id_token

    async def get_access_token(self) -> str:
        """
        Get a valid access_token, refreshing if necessary.

        Returns:
            Valid access_token

        Raises:
            ValueError: If no tokens are available
        """
        async with self._lock:
            if not self._tokens:
                raise ValueError("No tokens available")

            if self._tokens.is_expired(self._skew_seconds):
                logger.debug("Token expired, refreshing")
                await self._refresh()

            if not self._tokens.access_token:
                raise ValueError("No access_token available after refresh")

            return self._tokens.access_token

    async def refresh(self) -> TokenSet:
        """
        Force a token refresh.

        Returns:
            Fresh TokenSet
        """
        async with self._lock:
            await self._refresh()
            if not self._tokens:
                raise ValueError("Refresh failed")
            return self._tokens

    async def _refresh(self) -> None:
        """Internal refresh (must hold lock)."""
        if not self._tokens or not self._tokens.refresh_token:
            raise ValueError("No refresh_token available")

        new_tokens = await self._auth_client.refresh(self._tokens.refresh_token)
        self.tokens = new_tokens
        logger.debug("Tokens refreshed successfully")

    def auth0_sub(self) -> str | None:
        """Get the Auth0 subject from current tokens."""
        if not self._tokens:
            return None
        return self._tokens.auth0_sub()


class SageCoffeeClient:
    """
    High-level client for controlling Sage/Breville coffee machines.

    Combines authentication, REST API, and WebSocket functionality
    into a single convenient interface.
    """

    def __init__(
        self,
        client_id: str,
        refresh_token: str | None = None,
        tokens: TokenSet | None = None,
        store: ConfigStore | None = None,
        app: str | None = DEFAULT_APP,
        httpx_client: Any | None = None,
        ssl_context: Any | None = None,
        on_connection_change: Callable[[bool], None] | None = None,
    ):
        """
        Initialize the Sage Coffee client.

        Args:
            client_id: OAuth client ID
            refresh_token: Optional refresh token (creates TokenSet if provided)
            tokens: Optional existing TokenSet
            store: Optional ConfigStore for persistence
            app: App identifier for API requests (None falls back to DEFAULT_APP)
            httpx_client: Optional pre-configured httpx.AsyncClient
            ssl_context: Optional pre-configured SSL context for WebSocket
            on_connection_change: Called immediately when stream connectivity changes
        """
        self._client_id = client_id
        # Callers (e.g. a stale Home Assistant config entry) may pass None here;
        # normalise it so it never reaches a request header or the WebSocket URL.
        self._app = app or DEFAULT_APP
        self._store = store
        self._httpx_client = httpx_client
        self._ssl_context = ssl_context
        self._on_connection_change = on_connection_change

        # Set up auth client
        self._auth_client = AuthClient(client_id, httpx_client)

        # Set up tokens
        initial_tokens: TokenSet | None
        if tokens:
            initial_tokens = tokens
        elif refresh_token:
            initial_tokens = TokenSet(refresh_token=refresh_token)
        elif store:
            initial_tokens = store.get_token_set()
        else:
            initial_tokens = None

        # Set up token manager
        self._token_manager = TokenManager(
            self._auth_client,
            initial_tokens,
            store,
        )

        # Set up API client (lazy)
        self._api_client: BrevilleApiClient | None = None

        # Set up WS client (lazy)
        self._ws_client: BrevilleWsClient | None = None

        # Serialize each machine's read-modify-write operations independently.
        self._schedule_locks: dict[str, asyncio.Lock] = {}
        self._superseded_schedules: dict[str, Schedule] = {}
        self._pending_removals: dict[str, Schedule] = {}

        # Discovered appliances
        self._appliances: list[Appliance] | None = None

    @classmethod
    def from_config(
        cls, store: ConfigStore, *, on_connection_change: Callable[[bool], None] | None = None
    ) -> "SageCoffeeClient":
        """
        Create a client from a ConfigStore.

        Args:
            store: ConfigStore with credentials
            on_connection_change: Synchronous state stream connectivity observer

        Returns:
            Configured SageCoffeeClient

        Raises:
            ValueError: If store is not configured
        """
        if not store.is_configured():
            raise ValueError("ConfigStore is not configured (missing client_id or refresh_token)")

        return cls(
            client_id=store.client_id,
            store=store,
            app=store.app,
            on_connection_change=on_connection_change,
        )

    @property
    def token_manager(self) -> TokenManager:
        """Get the token manager."""
        return self._token_manager

    @property
    def tokens(self) -> TokenSet | None:
        """Get the current tokens."""
        return self._token_manager.tokens

    def _get_api_client(self) -> BrevilleApiClient:
        """Get or create the API client."""
        if self._api_client is None:
            self._api_client = BrevilleApiClient(
                get_id_token=self._token_manager.get_id_token,
                refresh_token_callback=self._token_manager.refresh,
                app=self._app,
                http_client=self._httpx_client,
            )
        return self._api_client

    @property
    def is_connected(self) -> bool:
        """Whether the state stream is connected, independent of cached reports."""
        return self._ws_client is not None and self._ws_client.is_connected

    def _get_ws_client(self) -> BrevilleWsClient:
        """Get or create the WebSocket client."""
        if self._ws_client is None:
            self._ws_client = BrevilleWsClient(
                get_id_token=self._token_manager.get_id_token,
                refresh_token_callback=self._token_manager.refresh,
                ssl_context=self._ssl_context,
                on_state=self._observe_schedule,
                on_connection_change=self._on_connection_change,
            )
        return self._ws_client

    async def close(self) -> None:
        """Close all connections."""
        if self._api_client:
            await self._api_client.close()
            self._api_client = None

        if self._ws_client:
            await self._ws_client.disconnect()
            self._ws_client = None

        await self._auth_client.close()
        self._superseded_schedules.clear()
        self._pending_removals.clear()

        self._appliances = None

    # Authentication methods

    async def bootstrap(self, username: str, password: str) -> TokenSet:
        """
        Bootstrap authentication with username/password.

        This should only be used once to obtain a refresh_token.
        After that, use the refresh_token for authentication.

        Args:
            username: User's email address
            password: User's password

        Returns:
            TokenSet with tokens
        """
        tokens = await self._auth_client.password_realm_login(username, password)
        self._token_manager.tokens = tokens
        logger.info("Bootstrap successful")
        return tokens

    async def refresh_tokens(self) -> TokenSet:
        """
        Refresh the current tokens.

        Returns:
            Fresh TokenSet
        """
        return await self._token_manager.refresh()

    # Appliance discovery

    async def list_appliances(self) -> list[Appliance]:
        """
        List all appliances for the current user.

        Returns:
            List of Appliance objects
        """
        sub = self._token_manager.auth0_sub()
        if not sub:
            # Need to refresh to get id_token with sub
            await self._token_manager.refresh()
            sub = self._token_manager.auth0_sub()
            if not sub:
                raise ValueError("Could not determine Auth0 user ID")

        api = self._get_api_client()
        self._appliances = await api.list_appliances(sub)
        return self._appliances

    async def get_appliance(self, serial: str | None = None) -> Appliance:
        """
        Get a specific appliance, or the first one if serial not specified.

        Args:
            serial: Optional serial number

        Returns:
            Appliance object

        Raises:
            ValueError: If no appliances found or serial not found
        """
        if self._appliances is None:
            await self.list_appliances()

        if not self._appliances:
            raise ValueError("No appliances found")

        if serial:
            for appliance in self._appliances:
                if appliance.serial_number == serial:
                    return appliance
            raise ValueError(f"Appliance {serial} not found")

        return self._appliances[0]

    # REST API methods

    def _guard_report(self, state: DeviceState) -> Callable[[], None]:
        """An intervening report or reconnect invalidates this authorization."""
        stream = self._ws_client
        generation = stream.connection_generation if stream and stream.is_listening else None

        def check() -> None:
            if (
                generation is not None
                and stream
                and (
                    not stream.is_connected
                    or not stream.is_listening
                    or stream.connection_generation != generation
                    or stream.get_last_state(state.serial_number) is not state
                )
            ):
                raise ReportUnavailableError

        return check

    async def _command_report(self, appliance: Appliance) -> DeviceState:
        """Read this connection's report or take an isolated one-shot snapshot."""
        serial = appliance.serial_number
        ws = self._ws_client
        try:
            async with asyncio.timeout(SCHEDULE_REPORT_TIMEOUT):
                if ws and ws.is_listening:
                    if not ws.is_connected:
                        raise ReportUnavailableError
                    return await ws.wait_for_state(serial, generation=ws.connection_generation)
                async with BrevilleWsClient(
                    self._token_manager.get_id_token, ssl_context=self._ssl_context
                ) as snapshot:
                    await snapshot.add_appliance(serial, self._app, appliance.model)
                    async with aclosing(snapshot.listen_states(auto_reconnect=False)) as states:
                        async for state in states:
                            if state.serial_number == serial:
                                return state
        except StreamAuthenticationError:
            raise
        except Exception as err:
            raise ReportUnavailableError from err
        raise ReportUnavailableError

    async def wake(self, serial: str | None = None) -> dict[str, Any]:
        """Request power-on only when a current report permits it."""
        return await self.set_state("ready", serial)

    async def sleep(self, serial: str | None = None) -> dict[str, Any]:
        """
        Put an appliance to sleep.

        Args:
            serial: Appliance serial (auto-selects if only one appliance)

        Returns:
            API response
        """
        appliance = await self.get_appliance(serial)
        api = self._get_api_client()
        return await api.sleep(appliance.serial_number)

    async def set_state(self, state: str, serial: str | None = None) -> dict[str, Any]:
        """
        Set the appliance state.

        Args:
            state: State to set (e.g., "ready", "asleep")
            serial: Appliance serial (auto-selects if only one appliance)

        Returns:
            API response
        """
        return await self.set_coffee_params({"state": state}, serial)

    async def set_coffee_params(
        self,
        params: dict[str, Any],
        serial: str | None = None,
    ) -> dict[str, Any]:
        """
        Set coffee parameters on an appliance.

        Args:
            params: Parameters to set
            serial: Appliance serial (auto-selects if only one appliance)

        Returns:
            API response
        """
        appliance = await self.get_appliance(serial)
        api = self._get_api_client()
        if params.get("state") == "ready":
            state = await self._command_report(appliance)
            if state.serial_number != appliance.serial_number:
                raise ReportUnavailableError
            if remote_wake_permission(state.reported) is False:
                raise RemoteWakeDisabledError
            if state.reported_state not in ("asleep", "warming", "ready"):
                raise ReportUnavailableError
            return await api.set_coffee_params(
                appliance.serial_number, params, before_send=self._guard_report(state)
            )
        return await api.set_coffee_params(appliance.serial_number, params)

    # -------------------------------------------------------------------------
    # Configuration methods
    # -------------------------------------------------------------------------

    async def set_volume(self, volume: int, serial: str | None = None) -> dict[str, Any]:
        """Set the beep/sound volume (0-100)."""
        appliance = await self.get_appliance(serial)
        api = self._get_api_client()
        return await api.set_volume(appliance.serial_number, volume)

    async def set_brightness(self, brightness: int, serial: str | None = None) -> dict[str, Any]:
        """Set the display brightness (0-100)."""
        appliance = await self.get_appliance(serial)
        api = self._get_api_client()
        return await api.set_brightness(appliance.serial_number, brightness)

    async def set_color_theme(self, theme: str, serial: str | None = None) -> dict[str, Any]:
        """Set the display color theme (dark or light)."""
        appliance = await self.get_appliance(serial)
        api = self._get_api_client()
        return await api.set_color_theme(appliance.serial_number, theme)

    async def set_appliance_name(self, name: str, serial: str | None = None) -> dict[str, Any]:
        """Set the appliance name."""
        appliance = await self.get_appliance(serial)
        api = self._get_api_client()
        return await api.set_appliance_name(appliance.serial_number, name)

    async def set_work_light_brightness(
        self, brightness: int, serial: str | None = None
    ) -> dict[str, Any]:
        """Set the work light (cup warmer) brightness (0-100)."""
        appliance = await self.get_appliance(serial)
        api = self._get_api_client()
        return await api.set_work_light_brightness(appliance.serial_number, brightness)

    def _observe_schedule(self, state: DeviceState) -> None:
        """Retire a pre-write snapshot even when the app later restores that schedule."""
        serial = state.serial_number
        previous = self._superseded_schedules.get(serial)
        if previous is None:
            return
        try:
            if state.wake_schedule != previous:
                del self._superseded_schedules[serial]
        except ValueError:
            # A partial snapshot cannot confirm a schedule change.
            return

    async def _read_schedule(self, appliance: Appliance) -> Schedule:
        """Get a full report, waiting for any preceding write to show up."""
        serial = appliance.serial_number
        try:
            async with asyncio.timeout(SCHEDULE_REPORT_TIMEOUT):
                if self._ws_client and self._ws_client.is_listening:
                    state = await self._ws_client.wait_for_state(serial)
                    while state.wake_schedule == self._superseded_schedules.get(serial):
                        state = await self._ws_client.wait_for_state(serial, after=state)
                    return state.wake_schedule

                # Standalone commands need a single snapshot. Keep this socket
                # independent of the public stream, including its callbacks.
                async with BrevilleWsClient(
                    self._token_manager.get_id_token, ssl_context=self._ssl_context
                ) as ws:
                    await ws.add_appliance(serial, self._app, appliance.model)
                    async with aclosing(ws.listen_states(auto_reconnect=False)) as states:
                        async for state in states:
                            if state.serial_number != serial:
                                continue
                            entries = state.wake_schedule
                            if entries != self._superseded_schedules.get(serial):
                                return entries
        except TimeoutError as exc:
            raise TimeoutError("Timed out waiting for a fresh wake schedule report") from exc
        raise TimeoutError("Stream ended without a fresh wake schedule report")

    async def _edit_schedule(
        self, serial: str | None, cron: str | None, enabled: bool, *, append: bool
    ) -> dict[str, Any] | None:
        appliance = await self.get_appliance(serial)
        serial = appliance.serial_number
        async with self._schedule_locks.setdefault(serial, asyncio.Lock()):
            existing = await self._read_schedule(appliance)
            self._superseded_schedules.pop(serial, None)
            updated = edit_schedule(existing, cron, enabled, append=append)
            if updated == existing:
                return None
            # The next report can arrive either before or after the HTTP response.
            # Never reuse the pre-write list for a second edit while waiting.
            self._superseded_schedules[serial] = existing
            try:
                return await self._get_api_client().set_wake_schedules(serial, updated)
            except Exception:
                self._superseded_schedules.pop(serial, None)
                raise

    def _check_removal_snapshot(self, state: DeviceState) -> None:
        """Cross-check an independent snapshot against the account listener."""
        serial = state.serial_number
        if state.reported_state not in ("ready", "warming"):
            raise ValueError("The machine must be awake to remove a schedule")
        if any(pending_change(state.raw_data.get(k, {})) for k in ("desired", "delta")):
            raise ValueError("A previous change is pending. Check the app first")
        stream = self._ws_client
        if not stream or not stream.is_listening:
            return
        live = stream.get_last_state(serial)
        if (
            not stream.is_connected
            or live is None
            or live.reported_state not in ("ready", "warming")
            or any(pending_change(live.raw_data.get(k, {})) for k in ("desired", "delta"))
            or live.wake_schedule != state.wake_schedule
            or (
                live.version is not None and (state.version is None or live.version > state.version)
            )
        ):
            raise ValueError("Conflicting schedule reports. Check the app before editing")

    async def remove_wake_schedule(self, cron: str, serial: str | None = None) -> None:
        """Remove one entry and verify the full replacement on a new subscription."""
        appliance = await self.get_appliance(serial)
        serial = appliance.serial_number
        async with (
            self._schedule_locks.setdefault(serial, asyncio.Lock()),
            BrevilleWsClient(self._token_manager.get_id_token, ssl_context=self._ssl_context) as ws,
        ):
            await ws.add_appliance(serial, self._app, appliance.model)
            async with aclosing(ws.listen_states(auto_reconnect=False)) as states:
                try:
                    async with asyncio.timeout(SCHEDULE_REPORT_TIMEOUT):
                        async for snapshot in states:
                            if snapshot.serial_number == serial:
                                break
                        else:
                            raise ReportUnavailableError
                        self._check_removal_snapshot(snapshot)
                        original = snapshot.wake_schedule
                        if original == self._superseded_schedules.get(serial) or (
                            serial in self._pending_removals
                            and self._pending_removals[serial] != original
                        ):
                            raise ValueError("Previous schedule change unconfirmed. Check the app")
                        updated = remove_one(original, cron)

                        def authorize() -> None:
                            if not ws.is_connected:
                                raise ReportUnavailableError
                            self._check_removal_snapshot(snapshot)
                            self._superseded_schedules[serial] = original
                            self._pending_removals[serial] = updated

                        await self._get_api_client().set_coffee_params(
                            serial, {"cfg": {"wake_schedule": updated}}, before_send=authorize
                        )
                    # The appliance can apply a change before the cloud clears
                    # desired. Give confirmation its own budget after the only POST.
                    async with asyncio.timeout(REMOVAL_CONFIRM_TIMEOUT):
                        await self._confirm_removal(appliance, states, snapshot, updated)
                except TimeoutError as err:
                    raise TimeoutError(
                        "Schedule removal unconfirmed. Check the app before editing again"
                    ) from err
                self._pending_removals.pop(serial, None)
                if not self._ws_client or not self._ws_client.is_listening:
                    self._superseded_schedules.pop(serial, None)

    async def _confirm_removal(
        self,
        appliance: Appliance,
        states: AsyncGenerator[DeviceState, None],
        snapshot: DeviceState,
        updated: Schedule,
    ) -> None:
        """Wait for a clean, newer report. Recheck a quiet stream without writing."""
        serial = snapshot.serial_number
        original = snapshot.wake_schedule
        newest = snapshot.version

        async def confirmed(reports: AsyncGenerator[DeviceState, None]) -> bool:
            nonlocal newest
            async for state in reports:
                if state.serial_number != serial:
                    continue
                if newest is not None and (state.version is None or state.version <= newest):
                    continue
                newest = state.version
                if any(pending_change(state.raw_data.get(key, {})) for key in ("desired", "delta")):
                    continue
                entries = state.wake_schedule
                if entries == original:
                    continue
                if entries != updated:
                    raise ValueError("The schedule changed during removal. Check the app")
                return True
            return False

        try:
            async with asyncio.timeout(SCHEDULE_REPORT_TIMEOUT):
                if await confirmed(states):
                    return
        except TimeoutError:
            # A fresh subscription supplies the current state even if no more
            # events arrive. Keep the version watermark across subscriptions.
            async with BrevilleWsClient(
                self._token_manager.get_id_token, ssl_context=self._ssl_context
            ) as verify:
                await verify.add_appliance(serial, self._app, appliance.model)
                async with aclosing(verify.listen_states(auto_reconnect=False)) as reports:
                    if await confirmed(reports):
                        return
        raise TimeoutError

    async def set_wake_schedule(
        self,
        cron: str,
        enabled: bool = True,
        serial: str | None = None,
    ) -> dict[str, Any]:
        """Add or toggle a wake schedule, preserving other entries and metadata."""
        if not cron:
            raise ValueError("A wake schedule cron is required")
        result = await self._edit_schedule(serial, cron, enabled, append=True)
        return result if result is not None else {}

    async def disable_wake_schedule(
        self, serial: str | None = None, cron: str | None = None
    ) -> dict[str, Any] | None:
        """Disable all wake schedules or one matching cron. Skip unchanged writes."""
        return await self._edit_schedule(serial, cron, False, append=False)

    # The methods below remain disabled until confirmed supported.
    #
    # async def set_grind_size(self, size: int, serial: str | None = None) -> dict[str, Any]:
    #     """Set the grind size (1-45)."""
    #     appliance = await self.get_appliance(serial)
    #     api = self._get_api_client()
    #     return await api.set_grind_size(appliance.serial_number, size)
    #
    # async def set_brew_temp(self, temp: float, serial: str | None = None) -> dict[str, Any]:
    #     """Set the brew boiler temperature in Celsius."""
    #     appliance = await self.get_appliance(serial)
    #     api = self._get_api_client()
    #     return await api.set_brew_temp(appliance.serial_number, temp)
    #
    # async def set_steam_temp(self, temp: float, serial: str | None = None) -> dict[str, Any]:
    #     """Set the steam boiler temperature in Celsius."""
    #     appliance = await self.get_appliance(serial)
    #     api = self._get_api_client()
    #     return await api.set_steam_temp(appliance.serial_number, temp)
    #
    async def _set_oracle_setting(self, key: str, value: int, serial: str | None) -> dict[str, Any]:
        appliance = await self.get_appliance(serial)
        if appliance.model not in ("BES995", "SES995"):
            raise ValueError("Setting unavailable on this model")
        state = await self._command_report(appliance)
        if state.reported_state not in ("ready", "warming") or pending_change(
            state.raw_data.get("desired", {})
        ):
            raise ValueError("Wait for the machine to wake and finish applying changes")
        cfg = state.reported.get("cfg")
        defaults = cfg.get("default") if isinstance(cfg, dict) else None
        defaults = defaults or state.reported.get("cfg.default")
        if not isinstance(defaults, dict) or type(defaults.get(key)) is not int:
            raise ReportUnavailableError
        return await self._get_api_client().set_coffee_params(
            appliance.serial_number, {"cfg": {key: value}}, before_send=self._guard_report(state)
        )

    async def set_auto_off_minutes(self, minutes: int, serial: str | None = None) -> dict[str, Any]:
        """Set the machine's idle timeout using its supported options."""
        if type(minutes) is not int or minutes not in (5, 10, 15, 20):
            raise ValueError("Choose 5, 10, 15 or 20 minutes")
        return await self._set_oracle_setting("idle_time", minutes, serial)

    async def set_temperature_unit(self, unit: str, serial: str | None = None) -> dict[str, Any]:
        """Set the display unit only. Telemetry remains Celsius."""
        if unit not in ("celsius", "fahrenheit"):
            raise ValueError("Choose celsius or fahrenheit")
        return await self._set_oracle_setting("temp_unit", int(unit == "fahrenheit"), serial)

    def _prepare_stream(self, serial: str | None, subscribe_all: bool) -> BrevilleWsClient:
        """Resolve subscriptions inside the stream's retry boundary."""

        async def subscriptions() -> list[tuple[str, str, str]]:
            if self.tokens is None:
                raise StreamAuthenticationError("No tokens available")
            if serial:
                appliances = [await self.get_appliance(serial)]
            elif subscribe_all:
                appliances = await self.list_appliances()
            else:
                appliances = []
            return [(a.serial_number, self._app, a.model) for a in appliances]

        ws = self._get_ws_client()
        ws.set_subscription_loader(subscriptions)
        return ws

    async def connect_state_stream(
        self,
        serial: str | None = None,
        subscribe_all: bool = True,
    ) -> BrevilleWsClient:
        """Connect once and register the requested appliances, propagating failures."""
        ws = self._prepare_stream(serial, subscribe_all)
        await ws.connect()
        return ws

    async def tail_state(
        self,
        serial: str | None = None,
        subscribe_all: bool = True,
    ) -> AsyncGenerator[DeviceState, None]:
        """Stream reports, retrying transient startup and connection failures.

        With no serial, subscribe to all appliances unless subscribe_all is false.
        StreamAuthenticationError indicates that credentials need attention.
        """
        ws = self._prepare_stream(serial, subscribe_all)
        async with aclosing(ws.listen_states()) as states:
            async for state in states:
                yield state

    def get_last_state(self, serial: str | None = None) -> DeviceState | None:
        """
        Get the last known state for an appliance.

        Args:
            serial: Appliance serial number

        Returns:
            Last known DeviceState, or None
        """
        if self._ws_client:
            return self._ws_client.get_last_state(serial)
        return None

    # Context manager

    async def __aenter__(self) -> "SageCoffeeClient":
        """Async context manager entry."""
        return self

    async def __aexit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        """Async context manager exit."""
        await self.close()
