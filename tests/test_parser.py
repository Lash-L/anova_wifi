import asyncio
from collections.abc import AsyncIterator
from http import HTTPStatus
from unittest.mock import AsyncMock, Mock

import aiohttp
import pytest

from anova_wifi import AnovaApi, NoDevicesFound, WebsocketFailure
from anova_wifi.exceptions import InvalidLogin, LoginUnreachable

pytestmark = pytest.mark.asyncio


@pytest.mark.asyncio
async def test_can_create() -> None:
    AnovaApi(aiohttp.ClientSession(), "", "")


async def test_can_create_with_personal_access_token() -> None:
    AnovaApi(aiohttp.ClientSession(), personal_access_token="anova-abc123")


async def test_requires_credentials() -> None:
    with pytest.raises(ValueError):
        AnovaApi(aiohttp.ClientSession())


async def test_rejects_both_pat_and_username_password() -> None:
    with pytest.raises(ValueError):
        AnovaApi(
            aiohttp.ClientSession(),
            "user",
            "pass",
            personal_access_token="anova-abc123",
        )


async def test_rejects_username_without_password() -> None:
    with pytest.raises(ValueError):
        AnovaApi(aiohttp.ClientSession(), username="user")


async def test_authenticate_with_personal_access_token_skips_firebase() -> None:
    api = AnovaApi(aiohttp.ClientSession(), personal_access_token="anova-abc123")

    result = await api.authenticate()

    assert result is True
    assert api.jwt == "anova-abc123"
    assert api._firebase_jwt == "anova-abc123"


async def test_create_websocket_cleans_up_when_no_devices_are_found(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Close the socket and clear its handler when discovery finds no devices."""
    monkeypatch.setattr("anova_wifi.parser.DEVICE_DISCOVERY_WAIT", 0)
    session = AsyncMock(closed=False)
    session.ws_connect.return_value.closed = False

    async def messages() -> AsyncIterator[aiohttp.WSMessage]:
        """Keep the socket open without announcing any devices."""
        await asyncio.Future()
        yield aiohttp.WSMessage(aiohttp.WSMsgType.TEXT, "", "")

    session.ws_connect.return_value.__aiter__.side_effect = messages
    api = AnovaApi(session, personal_access_token="anova-test")
    await api.authenticate()

    with pytest.raises(NoDevicesFound):
        await api.create_websocket()

    assert api.websocket_handler is None
    session.ws_connect.return_value.close.assert_awaited_once()
    session.ws_connect.assert_awaited_once()


async def test_create_websocket_clears_handler_after_failed_handshake() -> None:
    """Clear the handler when the server cannot establish the connection."""
    session = AsyncMock(closed=False)
    session.ws_connect.side_effect = aiohttp.ClientConnectionError()
    api = AnovaApi(session, personal_access_token="anova-test")
    await api.authenticate()

    with pytest.raises(WebsocketFailure):
        await api.create_websocket()

    assert api.websocket_handler is None
    session.ws_connect.assert_awaited_once()


async def test_disconnect_websocket_cancels_initial_handshake() -> None:
    """Cancel an unfinished handshake when disconnecting through the API."""
    started = asyncio.Event()
    cancelled = asyncio.Event()
    session = AsyncMock(closed=False)

    async def handshake(*args: object, **kwargs: object) -> None:
        """Wait for cancellation after signalling that the handshake started."""
        started.set()
        try:
            await asyncio.Future()
        finally:
            cancelled.set()

    session.ws_connect.side_effect = handshake
    api = AnovaApi(session, personal_access_token="anova-test")
    await api.authenticate()
    connecting = asyncio.create_task(api.create_websocket())
    try:
        await asyncio.wait_for(started.wait(), timeout=2)
        await api.disconnect_websocket()
        assert cancelled.is_set()
        assert api.websocket_handler is None
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(connecting, timeout=2)
    finally:
        connecting.cancel()
        await asyncio.gather(connecting, return_exceptions=True)


@pytest.mark.parametrize("endpoint", ["firebase", "anova"])
@pytest.mark.parametrize(
    "invalid_response",
    [
        pytest.param(None, id="null"),
        pytest.param(ValueError("bad JSON"), id="malformed"),
    ],
)
async def test_authenticate_rejects_invalid_auth_response_as_transient(
    endpoint: str, invalid_response: ValueError | None
) -> None:
    """Distinguish malformed auth replies from rejected credentials."""
    session = AsyncMock()
    firebase = AsyncMock(status=HTTPStatus.OK)
    anova = AsyncMock(status=HTTPStatus.OK)
    firebase.json.return_value = {"idToken": "firebase-token"}
    anova.json.return_value = {"jwt": "anova-token"}
    invalid = firebase if endpoint == "firebase" else anova
    invalid.json.side_effect = [invalid_response]
    session.post.side_effect = [firebase, anova]
    api = AnovaApi(session, "user", "password")

    with pytest.raises(LoginUnreachable):
        await api.authenticate()


@pytest.mark.parametrize(
    ("status", "payload", "error"),
    [
        pytest.param(
            HTTPStatus.BAD_REQUEST,
            {"error": {"message": "INVALID_LOGIN_CREDENTIALS"}},
            InvalidLogin,
            id="rejected",
        ),
        pytest.param(
            HTTPStatus.TOO_MANY_REQUESTS, {}, LoginUnreachable, id="rate-limited"
        ),
        pytest.param(
            HTTPStatus.SERVICE_UNAVAILABLE, {}, LoginUnreachable, id="unavailable"
        ),
        pytest.param(HTTPStatus.OK, {}, LoginUnreachable, id="missing-token"),
    ],
)
async def test_authenticate_classifies_firebase_failure(
    status: HTTPStatus, payload: dict[str, object], error: type[Exception]
) -> None:
    """Separate rejected credentials from service and response failures."""
    session = AsyncMock()
    session.post.return_value = Mock(
        status=status, json=AsyncMock(return_value=payload)
    )
    api = AnovaApi(session, "user", "password")

    with pytest.raises(error):
        await api.authenticate()


@pytest.mark.parametrize(
    "interrupt", ["discovery", "replacement", "overlapping replacements"]
)
async def test_shutdown_supersedes_setup(
    monkeypatch: pytest.MonkeyPatch, interrupt: str
) -> None:
    """Shutdown prevents pending setup from succeeding or reopening a socket."""
    monkeypatch.setattr("anova_wifi.parser.DEVICE_DISCOVERY_WAIT", 0.02)
    session = AsyncMock(closed=False)
    socket = session.ws_connect.return_value
    socket.closed = False
    discovered = asyncio.Event()
    closing = asyncio.Event()
    release = asyncio.Event()

    async def messages() -> AsyncIterator[aiohttp.WSMessage]:
        """Send the device list before holding the socket open."""
        yield aiohttp.WSMessage(
            aiohttp.WSMsgType.TEXT,
            '{"command":"EVENT_APC_WIFI_LIST","payload":'
            '[{"cookerId":"x","type":"a7","name":"Cooker","pairedAt":"now"}]}',
            "",
        )
        discovered.set()
        await asyncio.Future()

    async def close() -> None:
        """Pause closing so another API operation can run."""
        closing.set()
        await release.wait()

    async def expect_superseded() -> None:
        """Expect a setup failure once shutdown supersedes this request."""
        with pytest.raises(WebsocketFailure, match="superseded"):
            await api.create_websocket()

    socket.__aiter__.side_effect = messages
    socket.close.side_effect = close
    api = AnovaApi(session, personal_access_token="anova-test")
    await api.authenticate()
    try:
        async with asyncio.timeout(2), asyncio.TaskGroup() as tasks:
            if interrupt == "discovery":
                tasks.create_task(expect_superseded())
                await discovered.wait()
            else:
                await api.create_websocket()
                tasks.create_task(expect_superseded())
                await closing.wait()
                if interrupt == "overlapping replacements":
                    tasks.create_task(expect_superseded())
                    await asyncio.sleep(0)
            stopping = tasks.create_task(api.disconnect_websocket())
            await asyncio.sleep(0)
            release.set()
            await stopping
        session.ws_connect.assert_awaited_once()
        socket.close.assert_awaited_once()
        assert api.websocket_handler is None
    finally:
        release.set()
        await api.disconnect_websocket()


async def test_cancelled_api_disconnect_clears_handler() -> None:
    """Complete shutdown and clear the API reference without another call."""
    closing = asyncio.Event()
    release = asyncio.Event()

    async def disconnect() -> None:
        """Hold the handler's cleanup until the API caller is cancelled."""
        closing.set()
        await release.wait()

    api = AnovaApi(AsyncMock(), personal_access_token="anova-test")
    handler = Mock(disconnect=AsyncMock(side_effect=disconnect))
    api.websocket_handler = handler

    async def wait_for_cleanup() -> None:
        """Wait for the background task to release the handler reference."""
        while api.websocket_handler is not None:
            await asyncio.sleep(0)

    async with asyncio.timeout(2), asyncio.TaskGroup() as tasks:
        stopping = tasks.create_task(api.disconnect_websocket())
        await closing.wait()
        stopping.cancel()
        with pytest.raises(asyncio.CancelledError):
            await stopping
        release.set()
        await wait_for_cleanup()
    handler.disconnect.assert_awaited_once()
