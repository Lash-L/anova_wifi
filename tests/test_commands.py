import asyncio
from typing import Any
from unittest.mock import AsyncMock

import pytest

from anova_wifi import (
    AnovaCommand,
    APCUpdate,
    APCUpdateBinary,
    APCUpdateSensor,
    APCWifiDevice,
    CommandFailure,
    NoActiveCookError,
    WebsocketFailure,
)
from anova_wifi.mocks.anova_api import DUMMY_ID, anova_api_mock
from anova_wifi.websocket_handler import AnovaWebsocketHandler

pytestmark = pytest.mark.asyncio


def _make_handler() -> AnovaWebsocketHandler:
    """Create a handler with an open mock socket."""
    handler = AnovaWebsocketHandler("fb_jwt", "jwt", AsyncMock())
    handler.ws = AsyncMock(closed=False)
    return handler


def _cooking_update() -> APCUpdate:
    return APCUpdate(
        binary_sensor=APCUpdateBinary(cooking=True),
        sensor=APCUpdateSensor(mode="cook"),
    )


async def _respond_to_pending_command(
    handler: AnovaWebsocketHandler, success: bool
) -> None:
    """Simulate the device replying to whatever command was just sent."""
    await asyncio.sleep(0)
    assert handler.ws is not None
    sent_payload = handler.ws.send_json.call_args.args[0]
    handler.on_message(
        {
            "command": "RESPONSE",
            "requestId": sent_payload["requestId"],
            "payload": "bad",
        }
    )
    handler.on_message(
        {
            "command": "RESPONSE",
            "requestId": sent_payload["requestId"],
            "payload": {"status": "ok" if success else "error"},
        }
    )


async def test_send_command_resolves_on_successful_response() -> None:
    handler = _make_handler()
    asyncio.ensure_future(_respond_to_pending_command(handler, success=True))

    await handler.send_command(AnovaCommand.CMD_APC_SET_TARGET_TEMP, {"cookerId": "x"})

    assert handler._pending_commands == {}


async def test_send_command_raises_on_rejected_response() -> None:
    handler = _make_handler()
    asyncio.ensure_future(_respond_to_pending_command(handler, success=False))

    with pytest.raises(CommandFailure):
        await handler.send_command(AnovaCommand.CMD_APC_STOP, {"cookerId": "x"})


async def test_unmatched_response_is_ignored() -> None:
    """A stray or duplicate RESPONSE (unknown/already-resolved requestId) must not raise."""
    handler = _make_handler()

    handler.on_message(
        {"command": "RESPONSE", "requestId": "not-a-pending-request", "payload": {}}
    )

    assert handler._pending_commands == {}


async def test_send_command_raises_when_not_connected() -> None:
    handler = AnovaWebsocketHandler("fb_jwt", "jwt", AsyncMock())

    with pytest.raises(WebsocketFailure):
        await handler.send_command(AnovaCommand.CMD_APC_STOP, {"cookerId": "x"})


async def test_send_command_times_out(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("anova_wifi.websocket_handler.COMMAND_TIMEOUT", 0.01)
    handler = _make_handler()

    with pytest.raises(CommandFailure):
        await handler.send_command(AnovaCommand.CMD_APC_STOP, {"cookerId": "x"})


async def test_disconnect_fails_command_during_blocked_write() -> None:
    """Cancel a blocked write and fail its command on disconnect."""
    handler = _make_handler()
    ws = handler.ws
    assert isinstance(ws, AsyncMock)
    writing = asyncio.Event()
    cancelled = asyncio.Event()

    async def send_json(payload: dict[str, Any]) -> None:
        """Simulate a socket write that stays blocked until cancelled."""
        writing.set()
        try:
            await asyncio.Future()
        finally:
            cancelled.set()

    ws.send_json.side_effect = send_json
    command = asyncio.create_task(handler.send_command(AnovaCommand.CMD_APC_STOP, {}))
    try:
        await asyncio.wait_for(writing.wait(), timeout=2)
        await handler.disconnect()
        with pytest.raises(WebsocketFailure):
            await asyncio.wait_for(command, timeout=2)
        assert cancelled.is_set()
    finally:
        command.cancel()
        await asyncio.gather(command, return_exceptions=True)


async def test_send_command_wraps_connection_error() -> None:
    """Report a write-side connection error as a WebsocketFailure."""
    handler = _make_handler()
    ws = handler.ws
    assert isinstance(ws, AsyncMock)
    ws.send_json.side_effect = ConnectionError("Connection lost")

    with pytest.raises(WebsocketFailure):
        await handler.send_command(AnovaCommand.CMD_APC_STOP, {})


async def test_device_without_handler_raises() -> None:
    device = APCWifiDevice(cooker_id="x", type="a5", paired_at="now", name="test")

    with pytest.raises(WebsocketFailure):
        await device.stop_cook()


async def test_update_running_cook_raises_without_active_cook() -> None:
    api = anova_api_mock()
    await api.authenticate()
    await api.create_websocket()
    device = api.websocket_handler.devices[DUMMY_ID]

    with pytest.raises(NoActiveCookError):
        await device.update_running_cook(target_temperature=60.0, temperature_unit="C")


async def test_update_running_cook_requires_at_least_one_param() -> None:
    device = APCWifiDevice(cooker_id="x", type="a5", paired_at="now", name="test")

    with pytest.raises(ValueError, match="At least one of"):
        await device.update_running_cook()


async def test_update_running_cook_requires_temperature_unit_with_target_temperature() -> (
    None
):
    device = APCWifiDevice(cooker_id="x", type="a5", paired_at="now", name="test")

    with pytest.raises(ValueError, match="temperature_unit is required"):
        await device.update_running_cook(target_temperature=60.0)


async def test_update_running_cook_sends_expected_payloads_when_cooking() -> None:
    api = anova_api_mock()
    await api.authenticate()
    await api.create_websocket()
    device = api.websocket_handler.devices[DUMMY_ID]
    device.last_update = _cooking_update()

    await device.update_running_cook(
        target_temperature=60.0, temperature_unit="C", cook_time_seconds=900
    )

    assert api.websocket_handler.sent_commands == [
        {
            "command": "CMD_APC_SET_TARGET_TEMP",
            "payload": {
                "cookerId": DUMMY_ID,
                "type": "a5",
                "targetTemperature": 60.0,
                "unit": "C",
            },
        },
        {
            "command": "CMD_APC_SET_TIMER",
            "payload": {"cookerId": DUMMY_ID, "type": "a5", "timer": 900},
        },
    ]


async def test_device_start_cook_sends_expected_payload() -> None:
    api = anova_api_mock()
    await api.authenticate()
    await api.create_websocket()
    device = api.websocket_handler.devices[DUMMY_ID]

    await device.start_cook(60.0, 3600, "C")

    assert api.websocket_handler.sent_commands == [
        {
            "command": "CMD_APC_START",
            "payload": {
                "cookerId": DUMMY_ID,
                "type": "a5",
                "targetTemperature": 60.0,
                "unit": "C",
                "timer": 3600,
            },
        }
    ]


async def test_device_stop_cook_sends_expected_payload() -> None:
    api = anova_api_mock()
    await api.authenticate()
    await api.create_websocket()
    device = api.websocket_handler.devices[DUMMY_ID]

    await device.stop_cook()

    assert api.websocket_handler.sent_commands == [
        {"command": "CMD_APC_STOP", "payload": {"cookerId": DUMMY_ID, "type": "a5"}}
    ]


async def test_device_command_failure_propagates() -> None:
    api = anova_api_mock(fail_commands=True)
    await api.authenticate()
    await api.create_websocket()
    device = api.websocket_handler.devices[DUMMY_ID]

    with pytest.raises(CommandFailure):
        await device.stop_cook()
