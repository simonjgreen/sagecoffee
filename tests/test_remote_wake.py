"""Guard wake across public command paths without guessing a missing flag."""

import asyncio
from unittest.mock import AsyncMock
import pytest
from sagecoffee import Appliance, SageCoffeeClient, TokenSet
from tests.mocks.ws_mock import MockWebSocket


def report(flag=True, version=2, state="asleep", serial="ABC"):
    return dict(
        messageType="stateReport",
        serialNumber=serial,
        version=version,
        data={
            "reported": {
                "state": state,
                "pairing": {"remote_wake": flag},
                "cfg.default": {"remote_wake_enable": True, "idle_time": 20, "temp_unit": 0},
            }
        },
    )


@pytest.fixture
async def machine(monkeypatch):
    async with SageCoffeeClient("id", tokens=TokenSet(id_token="test")) as client:
        client._appliances = [Appliance(serialNumber="ABC", model="BES995")]
        api = client._get_api_client()
        monkeypatch.setattr(api, "set_coffee_params", AsyncMock(return_value={"ok": True}))
        ws = client._get_ws_client()
        ws._ws = MockWebSocket()
        ws._running = True
        ws._set_connected(True)
        yield client, ws, api.set_coffee_params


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
    write.assert_awaited_once_with("ABC", {"state": "ready"})


async def test_one_shot(machine, monkeypatch):
    client, ws, write = machine
    await ws.disconnect()
    socket = MockWebSocket([report(serial="XYZ"), report(False)])
    monkeypatch.setattr("sagecoffee.ws_client.websockets.connect", AsyncMock(return_value=socket))
    with pytest.raises(ValueError, match="disabled"):
        await client.wake()
    write.assert_not_called()
    assert socket._closed
