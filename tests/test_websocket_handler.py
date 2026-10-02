import asyncio
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from unittest.mock import AsyncMock, Mock

import pytest
from aiohttp import ClientConnectionResetError, ClientSession, WSMsgType, web
from aiohttp.test_utils import TestServer

from anova_wifi.exceptions import InvalidLogin, LoginUnreachable, WebsocketFailure
from anova_wifi.web_socket_containers import AnovaCommand, APCUpdate, APCWifiDevice
from anova_wifi.websocket_handler import (
    WEBSOCKET_HEARTBEAT_SECONDS,
    AnovaWebsocketHandler,
)


async def _open_messages() -> AsyncIterator[object]:
    """Keep a mocked socket open without sending messages."""
    await asyncio.Future()
    yield None


async def _end_on(event: asyncio.Event) -> AsyncIterator[object]:
    """End an empty stream when the test signals EOF."""
    await event.wait()
    messages: tuple[object, ...] = ()
    for message in messages:
        yield message


@pytest.mark.asyncio
async def test_connect_passes_heartbeat_to_ws_connect() -> None:
    """Without a heartbeat, aiohttp can't detect a silently dead connection."""
    session = AsyncMock(closed=False)
    session.ws_connect.return_value.closed = False
    session.ws_connect.return_value.__aiter__.side_effect = _open_messages
    handler = AnovaWebsocketHandler(
        firebase_jwt="firebase_jwt", jwt="jwt", session=session
    )

    await handler.connect()

    session.ws_connect.assert_awaited_once_with(
        handler.url,
        params={
            "token": "firebase_jwt",
            "supportedAccessories": "APC",
            "platform": "android",
        },
        heartbeat=WEBSOCKET_HEARTBEAT_SECONDS,
    )
    await handler.disconnect()


@pytest.mark.asyncio
async def test_send_command_wraps_connection_reset_as_websocket_failure() -> None:
    """A dying transport races the reconnect logic - send_json can raise
    ClientConnectionResetError even though self.ws is still set. Callers
    only handle WebsocketFailure/CommandFailure, so the raw aiohttp
    exception must be wrapped rather than propagated as-is."""
    handler = AnovaWebsocketHandler(
        firebase_jwt="firebase_jwt", jwt="jwt", session=AsyncMock()
    )
    ws = handler.ws = AsyncMock(closed=False)
    ws.send_json.side_effect = ClientConnectionResetError(
        "Cannot write to closing transport"
    )

    with pytest.raises(WebsocketFailure):
        await handler.send_command(AnovaCommand.CMD_APC_STOP, {})


def test_state_push_caches_last_update_without_a_listener() -> None:
    """APCWifiDevice.available_commands needs last_update even with no
    update_listener attached, e.g. before HA has finished setting one up."""
    handler = AnovaWebsocketHandler(
        firebase_jwt="firebase_jwt", jwt="jwt", session=AsyncMock()
    )
    device = APCWifiDevice(cooker_id="x", type="pro", paired_at="now", name="test")
    handler.devices["x"] = device
    initial_last_update_received_at = device.last_update_received_at
    assert device.update_listener is None
    assert initial_last_update_received_at is None

    before = datetime.now(UTC)
    handler.on_message(
        {
            "command": "EVENT_APC_STATE",
            "payload": {
                "cookerId": "x",
                "type": "pro",
                "state": {
                    "job": {
                        "cook-time-seconds": 0,
                        "id": "job-id",
                        "mode": "COOK",
                        "ota-url": "",
                        "target-temperature": 60,
                        "temperature-unit": "C",
                    },
                    "job-status": {
                        "cook-time-remaining": 0,
                        "job-start-systick": 0,
                        "provisioning-pairing-code": 0,
                        "state": "COOKING",
                        "state-change-systick": 0,
                    },
                    "pin-info": {},
                    "temperature-info": {"water-temperature": 25.0},
                },
            },
        }
    )

    assert device.last_update is not None
    assert device.is_cooking is True
    assert device.last_update_received_at is not None
    assert before <= device.last_update_received_at
    assert device.last_update_received_at <= datetime.now(UTC)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "miss_heartbeat",
    [pytest.param(False, id="close"), pytest.param(True, id="timeout")],
)
async def test_reconnect_resumes_updates_for_existing_device(
    monkeypatch: pytest.MonkeyPatch, miss_heartbeat: bool
) -> None:
    """Resume updates on the original device after a close or missed heartbeat."""
    monkeypatch.setattr("anova_wifi.websocket_handler.RECONNECT_INITIAL_DELAY", 0.01)
    monkeypatch.setattr("anova_wifi.websocket_handler.WEBSOCKET_HEARTBEAT_SECONDS", 0.1)
    sockets: asyncio.Queue[web.WebSocketResponse] = asyncio.Queue()
    updates: asyncio.Queue[APCUpdate] = asyncio.Queue()
    attempts: list[str] = []
    pings_enabled = True
    first_command_received = asyncio.Event()

    async def websocket(request: web.Request) -> web.StreamResponse:
        """Serve a cooker and reject the first reconnect handshake."""
        attempts.append(request.query["token"])
        if len(attempts) == 2:
            return web.Response(status=503)
        ws = web.WebSocketResponse(autoping=False)
        await ws.prepare(request)
        await ws.send_json(
            {
                "command": "EVENT_APC_WIFI_LIST",
                "payload": [
                    {"cookerId": "x", "type": "a7", "pairedAt": "now", "name": "Cooker"}
                ],
            }
        )
        sockets.put_nowait(ws)
        async for msg in ws:
            if msg.type is WSMsgType.PING and pings_enabled:
                await ws.pong(msg.data)
            if msg.type is WSMsgType.TEXT:
                first_command_received.set()
        return ws

    async def send_state(ws: web.WebSocketResponse, mode: str) -> None:
        """Push a cooker update through the given connection."""
        await ws.send_json(
            {
                "command": "EVENT_APC_STATE",
                "payload": {
                    "cookerId": "x",
                    "type": "a7",
                    "state": {
                        "systemInfo": {"firmwareVersion": "1.0"},
                        "state": {"mode": mode},
                        "nodes": {
                            "waterTemperatureSensor": {
                                "current": {"celsius": 25},
                                "setpoint": {"celsius": 55},
                            },
                            "timer": {"mode": "idle", "initial": 300},
                            "lowWater": {"warning": False, "empty": False},
                        },
                    },
                },
            }
        )

    app = web.Application()
    app.router.add_get("/", websocket)
    async with TestServer(app) as server, ClientSession() as session:
        refresh_credentials = AsyncMock(
            side_effect=[
                LoginUnreachable("Invalid response from the authentication server"),
                ("refreshed", "jwt"),
                ("refreshed", "jwt"),
            ]
        )
        handler = AnovaWebsocketHandler(
            "original", "jwt", session, refresh_credentials=refresh_credentials
        )
        handler.url = str(server.make_url("/"))

        async def send_command() -> None:
            """Check that losing the socket fails an unacknowledged command."""
            with pytest.raises(WebsocketFailure, match="connection was lost"):
                await handler.send_command(AnovaCommand.CMD_APC_STOP, {})

        await handler.connect()
        try:
            async with asyncio.timeout(2):
                first_ws = await sockets.get()
                while "x" not in handler.devices:
                    await asyncio.sleep(0)
                device = handler.devices["x"]
                device.set_update_listener(updates.put_nowait)
                await first_ws.send_json({"command": "EVENT_APC_WIFI_LIST"})
                await first_ws.send_json(
                    {"command": "EVENT_APC_WIFI_LIST", "payload": [{"cookerId": []}]}
                )
                await first_ws.send_json(
                    {
                        "command": "EVENT_APC_STATE",
                        "payload": {
                            "cookerId": "x",
                            "type": "a7",
                            "state": {
                                "systemInfo": {"firmwareVersion": "1.0"},
                                "state": {"mode": "idle"},
                                "nodes": {"timer": None},
                            },
                        },
                    }
                )
                await send_state(first_ws, "idle")
                assert (await updates.get()).sensor.mode == "idle"

                async with asyncio.TaskGroup() as tasks:
                    tasks.create_task(send_command())
                    await first_command_received.wait()
                    if miss_heartbeat:
                        pings_enabled = False
                    else:
                        await first_ws.close()
                second_ws = await sockets.get()
                pings_enabled = True
                await send_state(second_ws, "cook")
                assert (await updates.get()).sensor.mode == "cook"
                assert handler.devices["x"] is device
        finally:
            await handler.disconnect()
        assert attempts == ["original", "refreshed", "refreshed"]
        assert refresh_credentials.await_count == 3


@pytest.mark.asyncio
async def test_reconnect_reports_rejected_credentials_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Stop reconnecting and report permanent rejection to the consumer."""
    monkeypatch.setattr("anova_wifi.websocket_handler.RECONNECT_INITIAL_DELAY", 0)
    session = AsyncMock(closed=False)
    drop = asyncio.Event()
    session.ws_connect.return_value.closed = False
    session.ws_connect.return_value.__aiter__.side_effect = lambda: _end_on(drop)
    error = InvalidLogin("Credentials rejected")
    refresh = AsyncMock(side_effect=error)
    reported = asyncio.Event()
    on_auth_error = Mock(side_effect=lambda _: reported.set())
    handler = AnovaWebsocketHandler(
        "original",
        "jwt",
        session,
        refresh_credentials=refresh,
        on_auth_error=on_auth_error,
    )

    try:
        await handler.connect()
        drop.set()
        await asyncio.wait_for(reported.wait(), timeout=2)
        with pytest.raises(InvalidLogin):
            await handler.connect()
        assert handler.ws is None
        on_auth_error.assert_called_once_with(error)
        refresh.assert_awaited_once()
        session.ws_connect.assert_awaited_once()
    finally:
        await handler.disconnect()


@pytest.mark.asyncio
async def test_disconnect_cancels_reconnect_in_progress(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cancel credential refresh without opening another socket."""
    monkeypatch.setattr("anova_wifi.websocket_handler.RECONNECT_INITIAL_DELAY", 0.01)
    refreshing = asyncio.Event()
    cancelled = asyncio.Event()
    session = AsyncMock(closed=False)
    drop = asyncio.Event()
    session.ws_connect.return_value.closed = False
    session.ws_connect.return_value.__aiter__.side_effect = lambda: _end_on(drop)

    async def refresh_credentials() -> tuple[str, str]:
        """Wait for cancellation after signalling that refresh started."""
        refreshing.set()
        try:
            await asyncio.Future()
        finally:
            cancelled.set()
        return "refreshed", "jwt"

    handler = AnovaWebsocketHandler(
        "original", "jwt", session, refresh_credentials=refresh_credentials
    )
    await handler.connect()
    try:
        drop.set()
        await asyncio.wait_for(refreshing.wait(), timeout=2)
    finally:
        await handler.disconnect()
    assert cancelled.is_set()
    assert handler.ws is None
    session.ws_connect.assert_awaited_once()


@pytest.mark.asyncio
async def test_concurrent_connects_share_one_handshake() -> None:
    """One caller's cancellation does not stop another's handshake."""
    started = asyncio.Event()
    release = asyncio.Event()
    session = AsyncMock(closed=False)
    ws = AsyncMock(closed=False)

    async def handshake(*args: object, **kwargs: object) -> object:
        """Keep the handshake open until both callers have started."""
        started.set()
        await release.wait()
        return ws

    session.ws_connect.side_effect = handshake
    ws.__aiter__.side_effect = _open_messages
    handler = AnovaWebsocketHandler("original", "jwt", session)
    try:
        async with asyncio.timeout(2), asyncio.TaskGroup() as tasks:
            first = tasks.create_task(handler.connect())
            await started.wait()
            tasks.create_task(handler.connect())
            await asyncio.sleep(0)
            first.cancel()
            await asyncio.gather(first, return_exceptions=True)
            release.set()
        session.ws_connect.assert_awaited_once()
    finally:
        await handler.disconnect()


@pytest.mark.asyncio
async def test_cancelling_only_connect_waiter_cancels_handshake() -> None:
    """Cancel the supervisor when no caller has claimed its connection."""
    session = AsyncMock(closed=False)
    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def handshake(*args: object, **kwargs: object) -> None:
        """Record when the pending handshake is cancelled."""
        started.set()
        try:
            await asyncio.Future()
        finally:
            cancelled.set()

    session.ws_connect.side_effect = handshake
    handler = AnovaWebsocketHandler("original", "jwt", session)
    try:
        async with asyncio.timeout(2):
            waiting = asyncio.create_task(handler.connect())
            await started.wait()
            waiting.cancel()
            with pytest.raises(asyncio.CancelledError):
                await waiting
            assert cancelled.is_set()
            assert handler.ws is None
    finally:
        await handler.disconnect()


@pytest.mark.asyncio
async def test_connect_waits_for_reconnect(monkeypatch: pytest.MonkeyPatch) -> None:
    """A second connect must wait for a replacement socket after EOF."""
    monkeypatch.setattr("anova_wifi.websocket_handler.RECONNECT_INITIAL_DELAY", 0)
    session = AsyncMock(closed=False)
    first = AsyncMock(closed=False)
    second = AsyncMock(closed=False)
    drop = asyncio.Event()
    reconnecting = asyncio.Event()
    release = asyncio.Event()

    async def refresh() -> tuple[str, str]:
        """Hold the reconnect open until the explicit connect is waiting."""
        reconnecting.set()
        await release.wait()
        return "refreshed", "jwt"

    first.__aiter__.side_effect = lambda: _end_on(drop)
    second.__aiter__.side_effect = _open_messages
    session.ws_connect.side_effect = [first, second]
    handler = AnovaWebsocketHandler(
        "original", "jwt", session, refresh_credentials=refresh
    )
    try:
        async with asyncio.timeout(2), asyncio.TaskGroup() as tasks:
            await handler.connect()
            drop.set()
            await reconnecting.wait()
            connecting = tasks.create_task(handler.connect())
            await asyncio.sleep(0)
            assert not connecting.done()
            release.set()
            await connecting
            assert handler.ws is second
    finally:
        await handler.disconnect()


@pytest.mark.asyncio
async def test_connect_fails_if_session_closes_after_handshake() -> None:
    """Wake the caller if the supervisor stops after signalling readiness."""
    session = AsyncMock(closed=True)
    socket = session.ws_connect.return_value
    socket.closed = False
    handler = AnovaWebsocketHandler("original", "jwt", session)
    try:
        async with asyncio.timeout(2):
            with pytest.raises(WebsocketFailure):
                await handler.connect()
        assert handler.ws is None
        socket.close.assert_awaited_once()
    finally:
        await handler.disconnect()


@pytest.mark.asyncio
async def test_cancelled_disconnect_finishes_before_next_connect() -> None:
    """Finish closing the first socket even if the caller stops waiting."""
    session = AsyncMock(closed=False)
    first = AsyncMock(closed=False)
    second = AsyncMock(closed=False)
    closing = asyncio.Event()
    release = asyncio.Event()

    async def close() -> None:
        """Hold the close handshake until the test releases it."""
        closing.set()
        await release.wait()

    first.close.side_effect = close
    first.__aiter__.side_effect = second.__aiter__.side_effect = _open_messages
    session.ws_connect.side_effect = [first, second]
    handler = AnovaWebsocketHandler("original", "jwt", session)
    try:
        async with asyncio.timeout(2), asyncio.TaskGroup() as tasks:
            await handler.connect()
            stopping = tasks.create_task(handler.disconnect())
            await closing.wait()
            stopping.cancel()
            with pytest.raises(asyncio.CancelledError):
                await stopping
            connecting = tasks.create_task(handler.connect())
            await asyncio.sleep(0)
            assert not connecting.done()
            release.set()
            await connecting
            assert handler.ws is second
            first.close.assert_awaited_once()
    finally:
        release.set()
        await handler.disconnect()
