"""Oracle settings are single-field requests only on a known awake machine."""

from unittest.mock import ANY

import pytest

from .test_remote_wake import report


@pytest.mark.parametrize(
    "method,value,key,wire",
    [
        *[("set_auto_off_minutes", n, "idle_time", n) for n in (5, 10, 15, 20)],
        ("set_temperature_unit", "celsius", "temp_unit", 0),
        ("set_temperature_unit", "fahrenheit", "temp_unit", 1),
    ],
)
async def test_setting(machine, method, value, key, wire):
    client, ws, write = machine
    ws._handle_message(report(state="ready"))
    await getattr(client, method)(value)
    write.assert_awaited_once_with("ABC", {"cfg": {key: wire}}, before_send=ANY)


@pytest.mark.parametrize("bad", ["asleep", "model", "partial", "pending"])
async def test_unavailable(machine, bad):
    client, ws, write = machine
    msg = report(state="asleep" if bad == "asleep" else "ready")
    if bad == "model":
        client._appliances[0].model = "BES985"
    if bad == "partial":
        del msg["data"]["reported"]["cfg.default"]
    if bad == "pending":
        msg["data"]["desired"] = {"cfg": {"default": {"temp_unit": 1}}}
    ws._handle_message(msg)
    for call, val in [
        (client.set_auto_off_minutes, 5),
        (client.set_temperature_unit, "fahrenheit"),
    ]:
        with pytest.raises(ValueError):
            await call(val)
    write.assert_not_called()


async def test_invalid(machine):
    client, ws, write = machine
    ws._handle_message(report(state="ready"))
    for value in [True, "10", 5.0, 30, 0]:
        with pytest.raises(ValueError):
            await client.set_auto_off_minutes(value)
    with pytest.raises(ValueError):
        await client.set_temperature_unit("C")
    write.assert_not_called()
