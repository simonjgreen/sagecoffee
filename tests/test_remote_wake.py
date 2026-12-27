"""Guard wake across public command paths without guessing a missing flag."""

import asyncio
from unittest.mock import ANY, AsyncMock

import pytest

from tests.mocks.ws_mock import MockWebSocket


def report(flag=True, version=2, state="asleep", serial="ABC"):
    return {
        "messageType": "stateReport",
        "serialNumber": serial,
        "version": version,
        "data": {
            "reported": {
                "state": state,
                "pairing": {"remote_wake": flag},
                "cfg.default": {"remote_wake_enable": True, "idle_time": 20, "temp_unit": 0},
            }
        },
    }


@pytest.mark.parametrize(
    "method,args",
    [("wake", ()), ("set_state", ("ready",)), ("set_coffee_params", ({"state": "ready"},))],
)
async def test_blocked(machine, method, args):
    client, ws, write = machine
    ws._handle_message(report(False))
    ws._handle_message(report(True, version=1))
    with pytest.raises(ValueError, match="disabled"):
        await getattr(client, method)(*args)
    write.assert_not_called()
    await client.sleep()
    write.assert_awaited_once_with("ABC", {"state": "asleep"})


@pytest.mark.parametrize(
    "variant", ["malformed", "missing", "disconnected", "other", "reconnect", "cancel"]
)
async def test_no_current_report(machine, variant, monkeypatch):
    client, ws, write = machine
    monkeypatch.setattr("sagecoffee.client.SCHEDULE_REPORT_TIMEOUT", 0.025)
    if variant == "malformed":
        ws._handle_message(report("false"))
    if variant == "missing":
        ws._handle_message(report(state=None))
    if variant == "disconnected":
        ws._set_connected(False)
    if variant == "other":
        ws._handle_message(report(serial="XYZ"))
    task = asyncio.create_task(client.wake())
    await asyncio.sleep(0)
    if variant == "reconnect":
        ws._set_connected(False)
        ws._set_connected(True)
        ws._handle_message(report())
    if variant == "cancel":
        task.cancel()
    with pytest.raises(asyncio.CancelledError if variant == "cancel" else ValueError):
        await task
    write.assert_not_called()


@pytest.mark.parametrize("legacy", [False, True])
async def test_current_report_and_legacy(machine, legacy):
    client, ws, write = machine
    message = report()
    if legacy:
        del message["data"]["reported"]["pairing"]
    ws._handle_message(message)
    await client.wake()
    write.assert_awaited_once_with("ABC", {"state": "ready"}, before_send=ANY)


async def test_one_shot(machine, monkeypatch):
    client, ws, write = machine
    await ws.disconnect()
    socket = MockWebSocket([report(serial="XYZ"), report(False)])
    monkeypatch.setattr("sagecoffee.ws_client.websockets.connect", AsyncMock(return_value=socket))
    with pytest.raises(ValueError, match="disabled"):
        await client.wake()
    write.assert_not_called()
    assert socket._closed


@pytest.mark.parametrize("version", [None, 2, 3])
async def test_partial_report_cannot_override_disabled(machine, version):
    client, ws, write = machine
    ws._handle_message(report(False))
    partial = report(version=version)
    partial["data"]["reported"] = {"state": "asleep"}
    ws._handle_message(partial)
    with pytest.raises(ValueError):
        await client.wake()
    write.assert_not_called()


@pytest.mark.parametrize("status", [401, 429, 200])
async def test_check_immediately_before_sending_and_never_retry(machine, status):
    import httpx

    from sagecoffee.http_api import BrevilleApiClient

    client, ws, _ = machine
    ws._handle_message(report())
    requests = []

    async def token():
        if status == 200:
            ws._set_connected(False)
            ws._set_connected(True)
            ws._handle_message(report(False))
        return "test"

    def handle(request):
        requests.append(request)
        ws._set_connected(False)
        return httpx.Response(status, headers={"Retry-After": "0"}, json={})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        client._api_client = BrevilleApiClient(token, AsyncMock(), http_client=http)
        with pytest.raises((ValueError, httpx.HTTPStatusError)):
            await client.wake()
    assert len(requests) == (0 if status == 200 else 1)
