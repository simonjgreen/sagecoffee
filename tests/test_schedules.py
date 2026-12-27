"""Wake schedule edits from standalone commands and long-running state streams."""

import asyncio
from contextlib import aclosing
from unittest.mock import ANY, AsyncMock, MagicMock

import pytest

from sagecoffee import Appliance, SageCoffeeClient, TokenSet
from sagecoffee.schedules import edit_schedule
from tests.mocks.ws_mock import MockWebSocket

WEEKDAY = {"cron": "00 07 * * 1-5", "on": True, "label": "app"}
WEEKEND = {"cron": "30 8 * * 6-7", "on": True}
DAILY = "0 6 * * *"


def report(entries, serial="ABC", *, dotted=False):
    default = {"wake_schedule": entries}
    return {
        "serialNumber": serial,
        "messageType": "stateReport",
        "data": {"reported": {"cfg.default": default} if dotted else {"cfg": {"default": default}}},
    }


@pytest.fixture
async def client(monkeypatch):
    async with SageCoffeeClient("id", tokens=TokenSet(id_token="test")) as client:
        client._appliances = [
            Appliance(serialNumber=serial, model="BES995") for serial in ["ABC", "XYZ"]
        ]

        def send(*args, before_send=None):
            if before_send:
                before_send()
            return {"success": True}

        monkeypatch.setattr(
            client._get_api_client(), "set_coffee_params", AsyncMock(side_effect=send)
        )
        yield client


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ("00 07 * * 1-5", "0 7 * * 5,4,3,2,1"),
        ("00 7 * * 1", "0  7 * * 1"),
        ("30 8 * * 6-7", "30 8 * * 06,7"),
        ("0 7 * * *", "0 7 * * 1,2,3,4,5,6,7"),
        ("0 7 * * 1-3,4-7", "0 7 * * *"),
    ],
)
def test_equivalent_times_keep_original_format(before, after):
    original = [{"cron": before, "on": False, "name": "coffee"}]
    assert edit_schedule(original, after, True, append=True) == [
        {"cron": before, "on": True, "name": "coffee"}
    ]
    assert original[0]["on"] is False


@pytest.mark.parametrize("other", ["0 7 * * 0", "0 7 * * 7-1", "0 7 * * MON", "0 7 8 * *", DAILY])
def test_no_guessing_for_different_or_unknown_cron(other):
    assert edit_schedule([WEEKDAY], other, False, append=False) == [WEEKDAY]


async def test_standalone_add_uses_serial_and_does_not_edit_cache(client, monkeypatch):
    socket = MockWebSocket([report([]), report([WEEKEND], serial="XYZ", dotted=True)])
    monkeypatch.setattr("sagecoffee.ws_client.websockets.connect", AsyncMock(return_value=socket))
    result = await client.set_wake_schedule(DAILY, False, "XYZ")
    assert result == {"success": True}
    assert socket._closed and socket._sent_messages[0]["serialNumber"] == "XYZ"
    assert client.get_last_state("XYZ") is None
    client._get_api_client().set_coffee_params.assert_awaited_once_with(
        "XYZ", {"cfg": {"wake_schedule": [WEEKEND, {"cron": DAILY, "on": False}]}}
    )


@pytest.mark.parametrize(
    "entries", [None, "none", {}, [WEEKDAY, 2], [{}], [{"cron": DAILY, "on": "no"}]]
)
async def test_refuse_malformed_lists(client, monkeypatch, entries):
    socket = MockWebSocket([report(entries)])
    monkeypatch.setattr("sagecoffee.ws_client.websockets.connect", AsyncMock(return_value=socket))
    with pytest.raises(ValueError):
        await client.set_wake_schedule(DAILY)
    client._get_api_client().set_coffee_params.assert_not_called()
    assert socket._closed


async def test_missing_schedule_is_not_empty(client, monkeypatch):
    message = report([])
    message["data"]["reported"] = {"state": "asleep"}
    socket = MockWebSocket([message])
    monkeypatch.setattr("sagecoffee.ws_client.websockets.connect", AsyncMock(return_value=socket))
    with pytest.raises(ValueError):
        await client.disable_wake_schedule()
    client._get_api_client().set_coffee_params.assert_not_called()


@pytest.mark.parametrize("entries", [[], [WEEKEND], [{**WEEKDAY, "on": False}]])
async def test_disable_no_match_skips_post(client, monkeypatch, entries):
    socket = MockWebSocket([report(entries)])
    monkeypatch.setattr("sagecoffee.ws_client.websockets.connect", AsyncMock(return_value=socket))
    assert await client.disable_wake_schedule("ABC", "0 7 * * 1-5") is None
    client._get_api_client().set_coffee_params.assert_not_called()


@pytest.mark.parametrize("cron", [None, "0 7 * * 1,2,3,4,5"])
async def test_disable_one_or_all_preserves_fields_and_order(client, monkeypatch, cron):
    socket = MockWebSocket([report([WEEKDAY, WEEKEND])])
    connect = AsyncMock(return_value=socket)
    monkeypatch.setattr("sagecoffee.ws_client.websockets.connect", connect)
    async with aclosing(client.tail_state("ABC")) as stream:
        first = await anext(stream)
        await client.disable_wake_schedule("ABC", cron)
        assert first.wake_schedule == [WEEKDAY, WEEKEND]
        assert client.is_connected and connect.await_count == 1
        expected = [{**WEEKDAY, "on": False}, {**WEEKEND, "on": cron is not None}]
        client._get_api_client().set_coffee_params.assert_awaited_once_with(
            "ABC", {"cfg": {"wake_schedule": expected}}
        )


async def test_no_stale_schedule_after_reconnect(client, monkeypatch):
    connect = AsyncMock(
        side_effect=[MockWebSocket([report([WEEKDAY])]), MockWebSocket([report([], "XYZ")])]
    )
    monkeypatch.setattr("sagecoffee.ws_client.websockets.connect", connect)
    monkeypatch.setattr("sagecoffee.ws_client.RECONNECT_BASE_DELAY", 0)
    monkeypatch.setattr("sagecoffee.client.SCHEDULE_REPORT_TIMEOUT", 0.03)
    client.token_manager.refresh = AsyncMock()
    async with aclosing(client.tail_state("ABC")) as stream:
        await anext(stream)
        await anext(stream)
        assert client.get_last_state("ABC") is not None
        with pytest.raises(TimeoutError):
            await client.set_wake_schedule(DAILY)
        client._get_api_client().set_coffee_params.assert_not_called()


async def test_parallel_writes_wait_for_previous_change(client, monkeypatch):
    first = report([])
    second = report([WEEKDAY])
    socket = MockWebSocket([first, first, second])
    monkeypatch.setattr("sagecoffee.ws_client.websockets.connect", AsyncMock(return_value=socket))
    async with asyncio.timeout(2), aclosing(client.tail_state("ABC")) as stream:
        await anext(stream)
        send = client._get_api_client().set_coffee_params
        sent = asyncio.Event()
        release = asyncio.Event()

        async def delay(*args):
            sent.set()
            await release.wait()
            return {"success": True}

        send.side_effect = delay
        one = asyncio.create_task(client.set_wake_schedule(WEEKDAY["cron"]))
        await sent.wait()
        two = asyncio.create_task(client.set_wake_schedule(DAILY))
        await asyncio.sleep(0)
        assert send.await_count == 1
        release.set()
        await one
        await anext(stream)
        await asyncio.sleep(0)
        assert send.await_count == 1
        await anext(stream)
        await two
        send.assert_awaited_with(
            "ABC", {"cfg": {"wake_schedule": [WEEKDAY, {"cron": DAILY, "on": True}]}}
        )


async def test_empty_lists_never_sent(client):
    api = client._get_api_client()
    with pytest.raises(ValueError):
        await api.set_wake_schedules("ABC", [])
    assert await api.disable_wake_schedule("ABC") is None
    api.set_coffee_params.assert_not_called()


async def test_app_can_restore_previous_setting_before_next_call(client, monkeypatch):
    initial = report([WEEKEND])
    changed = report([{**WEEKEND, "on": False}])
    socket = MockWebSocket([initial, changed, initial])
    monkeypatch.setattr("sagecoffee.ws_client.websockets.connect", AsyncMock(return_value=socket))
    async with asyncio.timeout(1), aclosing(client.tail_state("ABC")) as stream:
        await anext(stream)
        await client.disable_wake_schedule()
        await anext(stream)
        await anext(stream)
        await client.set_wake_schedule(DAILY)
        client._get_api_client().set_coffee_params.assert_awaited_with(
            "ABC", {"cfg": {"wake_schedule": [WEEKEND, {"cron": DAILY, "on": True}]}}
        )


async def test_noop_after_confirmation_does_not_block_next_call(client, monkeypatch):
    initial = report([WEEKEND])
    changed = report([{**WEEKEND, "on": False}])
    connect = AsyncMock(side_effect=[MockWebSocket([msg]) for msg in (initial, changed, initial)])
    monkeypatch.setattr("sagecoffee.ws_client.websockets.connect", connect)
    await client.disable_wake_schedule()
    assert await client.disable_wake_schedule() is None
    await client.set_wake_schedule(DAILY)
    assert client._get_api_client().set_coffee_params.await_count == 2


async def test_timeout_closes_snapshot_and_sends_nothing(client, monkeypatch):
    class QuietSocket(MockWebSocket):
        async def __anext__(self):
            await asyncio.Event().wait()

    socket = QuietSocket()
    monkeypatch.setattr("sagecoffee.ws_client.websockets.connect", AsyncMock(return_value=socket))
    monkeypatch.setattr("sagecoffee.client.SCHEDULE_REPORT_TIMEOUT", 0.03)
    with pytest.raises(TimeoutError, match="fresh wake schedule"):
        await client.disable_wake_schedule()
    client._get_api_client().set_coffee_params.assert_not_called()
    assert socket._closed


def test_cli_disables_one_schedule(monkeypatch):
    from typer.testing import CliRunner

    from sagecoffee.cli.main import app

    client = AsyncMock()
    client.__aenter__.return_value = client
    monkeypatch.setattr("sagecoffee.cli.main.get_store", MagicMock())
    monkeypatch.setattr(SageCoffeeClient, "from_config", MagicMock(return_value=client))
    result = CliRunner().invoke(
        app, ["set", "wake-schedule", "--serial", "XYZ", "--disable", "--cron", DAILY]
    )
    assert result.exit_code == 0, result.output
    client.disable_wake_schedule.assert_awaited_once_with("XYZ", cron=DAILY)
    client.set_wake_schedule.assert_not_called()


def awake(entries, phase="ready", pending=None):
    msg = report(entries)
    msg["data"]["reported"]["state"] = phase
    if pending:
        msg["data"]["desired"] = pending
    return msg


@pytest.mark.parametrize(
    "msg",
    [
        awake([WEEKDAY]),
        awake([WEEKDAY, WEEKDAY]),
        awake([WEEKEND, WEEKEND]),
        awake([WEEKDAY, WEEKEND], "asleep"),
        awake([WEEKDAY, WEEKEND], pending="bad"),
        awake([WEEKDAY, WEEKEND], pending={"cfg.default": {"wake_schedule": []}}),
        awake([WEEKDAY, {}]),
        awake("none"),
        awake(None),
    ],
)
async def test_remove_refuses_unreliable_or_final(client, monkeypatch, msg):
    socket = MockWebSocket([msg])
    monkeypatch.setattr("sagecoffee.ws_client.websockets.connect", AsyncMock(return_value=socket))
    with pytest.raises(ValueError):
        await client.remove_wake_schedule("0 7 * * 1-5")
    client._get_api_client().set_coffee_params.assert_not_called()


async def test_remove_verifies_full_schedule(client, monkeypatch):
    keep = {"cron": "0 7 * * 6,7", "on": False, "label": "app"}
    before = awake([WEEKDAY, keep, WEEKEND])
    after = awake([keep, WEEKEND])
    for msg in (before, after):
        msg["data"]["desired"] = {
            "REQUEST": "None",
            "REQUESTID": "test",
            "PACKAGE_VERSION": "2.13.11",
        }
    socket = MockWebSocket([before, before, after])
    monkeypatch.setattr("sagecoffee.ws_client.websockets.connect", AsyncMock(return_value=socket))
    await client.remove_wake_schedule("0 7 * * 1,2,3,4,5")
    client._get_api_client().set_coffee_params.assert_awaited_once_with(
        "ABC", {"cfg": {"wake_schedule": [keep, WEEKEND]}}, before_send=ANY
    )
    assert socket._closed


async def test_unconfirmed_removal_stops_next_write(client, monkeypatch):
    before = awake([WEEKDAY, WEEKEND])
    monkeypatch.setattr(
        "sagecoffee.ws_client.websockets.connect",
        AsyncMock(side_effect=[MockWebSocket([before, before]), MockWebSocket([before])]),
    )
    with pytest.raises(TimeoutError):
        await client.remove_wake_schedule(WEEKDAY["cron"])
    with pytest.raises(ValueError):
        await client.remove_wake_schedule(WEEKEND["cron"])
    assert client._get_api_client().set_coffee_params.await_count == 1


async def test_changed_schedule_while_deleting(client, monkeypatch):
    before = awake([WEEKDAY, WEEKEND])
    changed = awake([WEEKDAY, WEEKEND, {"cron": DAILY, "on": True}])
    socket = MockWebSocket([before, changed])
    monkeypatch.setattr("sagecoffee.ws_client.websockets.connect", AsyncMock(return_value=socket))
    with pytest.raises(ValueError, match="changed"):
        await client.remove_wake_schedule(WEEKDAY["cron"])
    assert client._get_api_client().set_coffee_params.await_count == 1


async def test_remove_refuses_snapshot_older_than_main_stream(machine, monkeypatch):
    client, ws, write = machine
    ws._handle_message(dict(awake([WEEKDAY, WEEKEND, {"cron": DAILY, "on": True}]), version=10))
    socket = MockWebSocket(
        [dict(awake([WEEKDAY, WEEKEND]), version=9), dict(awake([WEEKEND]), version=11)]
    )
    monkeypatch.setattr("sagecoffee.ws_client.websockets.connect", AsyncMock(return_value=socket))
    with pytest.raises(ValueError):
        await client.remove_wake_schedule(WEEKDAY["cron"])
    write.assert_not_called()


async def test_confirmation_requires_new_version(client, monkeypatch):
    socket = MockWebSocket(
        [dict(awake([WEEKDAY, WEEKEND]), version=9), dict(awake([WEEKEND]), version=9)]
    )
    monkeypatch.setattr("sagecoffee.ws_client.websockets.connect", AsyncMock(return_value=socket))
    with pytest.raises(TimeoutError):
        await client.remove_wake_schedule(WEEKDAY["cron"])


async def test_conflicting_confirmation_does_not_authorize_more_deletes(client, monkeypatch):
    before = awake([WEEKDAY, WEEKEND])
    changed = awake([WEEKDAY, WEEKEND, {"cron": DAILY, "on": True}])
    monkeypatch.setattr(
        "sagecoffee.ws_client.websockets.connect",
        AsyncMock(
            side_effect=[
                MockWebSocket([before, changed]),
                MockWebSocket([changed, awake([WEEKDAY, {"cron": DAILY, "on": True}])]),
            ]
        ),
    )
    with pytest.raises(ValueError):
        await client.remove_wake_schedule(WEEKDAY["cron"])
    with pytest.raises(ValueError):
        await client.remove_wake_schedule(WEEKEND["cron"])
    assert client._get_api_client().set_coffee_params.await_count == 1


class QuietSocket(MockWebSocket):
    """A live subscription that stops sending updates after the first reports."""

    async def __anext__(self):
        try:
            return await super().__anext__()
        except StopAsyncIteration:
            await asyncio.Event().wait()


@pytest.mark.parametrize("result", ["clear", "pending", "delta", "stale", "conflict", "silent"])
async def test_recheck_delayed_removal_once_without_reposting(client, monkeypatch, result):
    # The Oracle can report the right list while desired still contains the edit.
    before = [WEEKDAY, WEEKEND, {"cron": DAILY, "on": False}]
    after = before[:2]
    pending = {"cfg": {"default": {"wake_schedule": after}}}
    first = QuietSocket(
        [
            dict(awake(before), version=10),
            dict(awake(before, pending=pending), version=11),
            dict(awake(after, pending=pending), version=12),
        ]
    )
    msg = awake([WEEKEND] if result == "conflict" else after)
    msg["version"] = 11 if result == "stale" else 13
    if result in ("pending", "delta"):
        msg["data"]["desired" if result == "pending" else "delta"] = pending
    second = QuietSocket([msg] if result != "silent" else [])
    connect = AsyncMock(side_effect=[first, second])
    monkeypatch.setattr("sagecoffee.ws_client.websockets.connect", connect)
    monkeypatch.setattr("sagecoffee.client.SCHEDULE_REPORT_TIMEOUT", 0.04)
    monkeypatch.setattr("sagecoffee.client.REMOVAL_CONFIRM_TIMEOUT", 0.18)
    if result == "clear":
        await client.remove_wake_schedule(DAILY)
        assert "ABC" not in client._pending_removals
    else:
        with pytest.raises(ValueError if result == "conflict" else TimeoutError):
            await client.remove_wake_schedule(DAILY)
        assert client._pending_removals["ABC"] == after
    assert connect.await_count == 2
    assert first._closed and second._closed
    client._get_api_client().set_coffee_params.assert_awaited_once_with(
        "ABC", {"cfg": {"wake_schedule": after}}, before_send=ANY
    )


async def test_remove_refuses_pending_delta(client, monkeypatch):
    msg = awake([WEEKDAY, WEEKEND])
    msg["data"]["delta"] = {"cfg": {"default": {"wake_schedule": [WEEKDAY]}}}
    socket = MockWebSocket([msg])
    monkeypatch.setattr("sagecoffee.ws_client.websockets.connect", AsyncMock(return_value=socket))
    with pytest.raises(ValueError, match="pending"):
        await client.remove_wake_schedule(WEEKDAY["cron"])
    client._get_api_client().set_coffee_params.assert_not_called()


async def test_cancel_during_confirmation_never_reposts(client, monkeypatch):
    sent = asyncio.Event()
    socket = QuietSocket([awake([WEEKDAY, WEEKEND])])
    connect = AsyncMock(return_value=socket)
    monkeypatch.setattr("sagecoffee.ws_client.websockets.connect", connect)
    post = client._get_api_client().set_coffee_params

    def send(*args, before_send):
        before_send()
        sent.set()

    post.side_effect = send
    task = asyncio.create_task(client.remove_wake_schedule(WEEKDAY["cron"]))
    await asyncio.wait_for(sent.wait(), 1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert socket._closed and connect.await_count == 1
    assert post.await_count == 1 and client._pending_removals["ABC"] == [WEEKEND]
