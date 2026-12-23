"""Exercise the real WebSocket transport without a cloud account."""

import asyncio
import json
from contextlib import aclosing

import pytest
from websockets.asyncio.server import serve

from sagecoffee import ws_client
from sagecoffee.ws_client import BrevilleWsClient


@pytest.mark.integration
async def test_transport_reconnect_and_quiet_appliance(monkeypatch):
    """No state during idle time, one reconnect and no replay after a drop."""
    events = []
    registrations = []
    idle = asyncio.Event()
    drop = asyncio.Event()

    async def handler(socket):
        registrations.append(json.loads(await socket.recv()))
        if len(registrations) == 1:
            await socket.send(
                json.dumps(
                    {
                        "messageType": "stateReport",
                        "serialNumber": "ABC",
                        "data": {"reported": {"state": "asleep", "errors": []}},
                    }
                )
            )
            # The server answers transport pings automatically. No state reports
            # are required to keep a sleeping machine online.
            for _ in range(2):
                assert json.loads(await socket.recv()) == {"action": "ping"}
            idle.set()
            await drop.wait()
            socket.transport.abort()
        else:
            await socket.send("invalid json")
            await socket.send('{"messageType":"stateReport","serialNumber":"ABC","data":null}')
            await socket.send(
                json.dumps(
                    {
                        "messageType": "stateReport",
                        "serialNumber": "ABC",
                        "data": {"reported": {"state": "ready", "errors": [{"code": 29120}]}},
                    }
                )
            )
            await socket.wait_closed()

    async def token():
        return "test"

    async with asyncio.timeout(5), serve(handler, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        monkeypatch.setattr(ws_client, "WS_URL", f"ws://127.0.0.1:{port}")
        monkeypatch.setattr(ws_client, "RECONNECT_BASE_DELAY", 0)
        ws = BrevilleWsClient(token, ping_interval=0.05, on_connection_change=events.append)
        async with ws, aclosing(ws.listen_states()) as stream:
            await ws.add_appliance("ABC")
            assert (await anext(stream)).reported_state == "asleep"
            await idle.wait()
            assert ws.is_connected and events == [True]
            drop.set()
            assert (await anext(stream)).errors == [{"code": 29120}]
            assert events == [True, False, True]
        assert events == [True, False, True, False]
        assert (
            registrations
            == [
                {
                    "action": "addAppliance",
                    "serialNumber": "ABC",
                    "model": "BES995",
                    "app": "sageCoffee",
                }
            ]
            * 2
        )
