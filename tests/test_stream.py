"""Connection, authentication and cache behaviour of the public state stream."""

import asyncio
from contextlib import aclosing
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from websockets.datastructures import Headers
from websockets.exceptions import InvalidStatus
from websockets.http11 import Response

from sagecoffee import Appliance, DeviceState, SageCoffeeClient, StreamAuthenticationError, TokenSet
from sagecoffee.ws_client import BrevilleWsClient
from tests.mocks.ws_mock import MockWebSocket

READY = {
    "messageType": "stateReport",
    "serialNumber": "ABC",
    "data": {"reported": {"state": "ready", "errors": [{"code": 29120}]}},
}


@pytest.mark.parametrize("errors", [[], [{"code": 29120}], [None, {"code": "31102"}, {}]])
def test_structured_errors(errors):
    state = DeviceState(serial_number="ABC", raw_data={"reported": {"errors": errors}})
    assert state.errors == errors


@pytest.mark.parametrize("reported", [{}, {"errors": None}, {"errors": "[]"}, {"errors": {}}])
def test_unknown_is_not_clear(reported):
    state = DeviceState(serial_number="ABC", raw_data={"reported": reported})
    assert state.errors is None


async def test_cached_state_not_replayed_after_listener_restart():
    seen = []
    ws = BrevilleWsClient(AsyncMock(), on_state=seen.append)
    ws._handle_message(READY)
    ws._ws = MockWebSocket(
        [
            {**READY, "data": "bad"},
            {**READY, "data": {"reported": None}},
            {**READY, "data": {"desired": {"state": "asleep"}}},
            {**READY, "serialNumber": []},
            {**READY, "serialNumber": "XYZ"},
            READY,
        ]
    )
    states = [s async for s in ws.listen_states(auto_reconnect=False)]
    assert [s.serial_number for s in states] == ["XYZ", "ABC"]
    assert seen[1:] == states
    assert states[-1] is not seen[0]


@pytest.fixture
def no_delay(monkeypatch):
    monkeypatch.setattr("sagecoffee.ws_client.RECONNECT_BASE_DELAY", 0)


async def test_tail_recovers_discovery_registration_and_clean_close(monkeypatch, no_delay):
    events = []
    failed = MockWebSocket()
    failed.send = AsyncMock(side_effect=TimeoutError())
    first = MockWebSocket([READY])
    second = MockWebSocket([{**READY, "serialNumber": "XYZ"}])
    connect = AsyncMock(side_effect=[TimeoutError(), failed, first, OSError(), second])
    monkeypatch.setattr("sagecoffee.ws_client.websockets.connect", connect)
    client = SageCoffeeClient(
        "id", tokens=TokenSet(id_token="test"), on_connection_change=events.append
    )
    machines = [Appliance(serialNumber=s, model="BES995") for s in ("ABC", "XYZ")]
    client.list_appliances = AsyncMock(side_effect=[httpx.ConnectError("offline"), machines])
    client.token_manager.refresh = AsyncMock()
    async with asyncio.timeout(2), client, aclosing(client.tail_state()) as stream:
        assert not client.is_connected
        assert (await anext(stream)).serial_number == "ABC"
        assert events == [False, True]
        assert failed._closed
        assert client.is_connected
        assert (await anext(stream)).serial_number == "XYZ"
        assert events == [False, True, False, True]
        assert client.get_last_state("ABC").errors == [{"code": 29120}]
        for socket in (first, second):
            assert [msg["serialNumber"] for msg in socket._sent_messages] == ["ABC", "XYZ"]
        await stream.aclose()
        assert second._closed
        assert not client.is_connected
    assert events == [False, True, False, True, False]


def status_error(code):
    req = httpx.Request("POST", "https://example.test/oauth/token")
    return httpx.HTTPStatusError("denied", request=req, response=httpx.Response(code, request=req))


@pytest.mark.parametrize("code", [400, 401, 403])
async def test_rejected_refresh_ends_stream(monkeypatch, no_delay, code):
    events = []
    connect = AsyncMock(return_value=MockWebSocket([READY]))
    monkeypatch.setattr("sagecoffee.ws_client.websockets.connect", connect)
    refresh = AsyncMock(side_effect=status_error(code))
    ws = BrevilleWsClient(
        AsyncMock(return_value="test"), refresh, on_connection_change=events.append
    )
    async with asyncio.timeout(2), aclosing(ws.listen_states()) as stream:
        await anext(stream)
        with pytest.raises(StreamAuthenticationError):
            await anext(stream)
    assert events == [True, False]
    assert connect.await_count == refresh.await_count == 1


@pytest.mark.parametrize("mode", ["handshake", "forbidden"])
async def test_repeated_rejection_stops_after_one_refresh(monkeypatch, no_delay, mode):
    def reject():
        if mode == "handshake":
            return InvalidStatus(Response(403, "Forbidden", Headers()))
        return MockWebSocket([{"message": "Forbidden"}])

    connect = AsyncMock(side_effect=[reject(), reject(), MockWebSocket([READY])])
    monkeypatch.setattr("sagecoffee.ws_client.websockets.connect", connect)
    refresh = AsyncMock()
    ws = BrevilleWsClient(AsyncMock(return_value="test"), refresh)
    async with asyncio.timeout(2), aclosing(ws.listen_states()) as stream:
        with pytest.raises(StreamAuthenticationError):
            await anext(stream)
    assert not ws.is_connected
    assert refresh.await_count == 1
    assert connect.await_count == 2


async def test_transient_refresh_failure_and_callback_error(monkeypatch, no_delay):
    events = Mock(side_effect=RuntimeError("broken observer"))
    connect = AsyncMock(side_effect=[MockWebSocket(), MockWebSocket([READY])])
    monkeypatch.setattr("sagecoffee.ws_client.websockets.connect", connect)
    refresh = AsyncMock(side_effect=[status_error(503), None])
    ws = BrevilleWsClient(AsyncMock(return_value="test"), refresh, on_connection_change=events)
    async with asyncio.timeout(2), aclosing(ws.listen_states()) as stream:
        assert (await anext(stream)).reported_state == "ready"
    assert refresh.await_count == 2
    assert [call.args[0] for call in events.call_args_list] == [True, False, True, False]


async def test_disconnect_interrupts_backoff(monkeypatch):
    disconnected = asyncio.Event()
    connect = AsyncMock(return_value=MockWebSocket())
    monkeypatch.setattr("sagecoffee.ws_client.websockets.connect", connect)
    ws = BrevilleWsClient(
        AsyncMock(return_value="test"),
        on_connection_change=lambda up: None if up else disconnected.set(),
    )
    ws._reconnect_delay = 30
    task = asyncio.create_task(anext(ws.listen_states(), None))
    async with asyncio.timeout(1):
        await disconnected.wait()
        await ws.disconnect()
        assert await task is None
    assert connect.await_count == 1


async def test_disconnect_during_handshake_never_announces_connected(monkeypatch):
    started = asyncio.Event()
    finish = asyncio.Event()
    socket = MockWebSocket([READY])
    events = []

    async def deferred_connect(*args, **kwargs):
        started.set()
        await finish.wait()
        return socket

    monkeypatch.setattr("sagecoffee.ws_client.websockets.connect", deferred_connect)
    ws = BrevilleWsClient(AsyncMock(return_value="test"), on_connection_change=events.append)
    async with asyncio.timeout(1), aclosing(ws.listen_states()) as stream:
        task = asyncio.create_task(anext(stream, None))
        await started.wait()
        await ws.disconnect()
        finish.set()
        assert await task is None
        assert True not in events
        assert socket._closed


async def test_initial_missing_token_does_not_retry():
    events = []
    async with SageCoffeeClient("id", on_connection_change=events.append) as client:
        async with asyncio.timeout(1), aclosing(client.tail_state()) as stream:
            with pytest.raises(StreamAuthenticationError):
                await anext(stream)
        assert events == [False]


async def test_one_shot_stream_and_explicit_disconnect(monkeypatch):
    socket = MockWebSocket([READY])
    events = []
    monkeypatch.setattr("sagecoffee.ws_client.websockets.connect", AsyncMock(return_value=socket))
    client = SageCoffeeClient(
        "id", tokens=TokenSet(id_token="test"), on_connection_change=events.append
    )
    client.get_appliance = AsyncMock(return_value=Appliance(serialNumber="ABC", model="BES995"))
    async with client:
        ws = await client.connect_state_stream("ABC")
        assert client.is_connected
        assert socket._sent_messages[0]["serialNumber"] == "ABC"
        await ws.disconnect()
        await ws.disconnect()
        assert not client.is_connected
    assert events == [True, False]


async def test_connection_refused_without_retry(monkeypatch):
    connect = AsyncMock(side_effect=InvalidStatus(Response(401, "Unauthorized", Headers())))
    monkeypatch.setattr("sagecoffee.ws_client.websockets.connect", connect)
    ws = BrevilleWsClient(AsyncMock(return_value="test"), AsyncMock())
    with pytest.raises(StreamAuthenticationError):
        await anext(ws.listen_states(auto_reconnect=False))
    assert connect.await_count == 1
