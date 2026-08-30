from unittest.mock import AsyncMock, patch

import aiohttp
import pytest

from anova_wifi import AnovaApi, NoDevicesFound, WebsocketFailure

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


async def test_create_websocket_clears_handler_when_no_devices_found() -> None:
    api = AnovaApi(aiohttp.ClientSession(), "user", "pass")
    api.jwt = "jwt"
    api._firebase_jwt = "firebase"
    handler = AsyncMock()
    handler.devices = {}
    with patch("anova_wifi.parser.AnovaWebsocketHandler", return_value=handler), patch(
        "anova_wifi.parser.asyncio.sleep", new=AsyncMock()
    ):
        with pytest.raises(NoDevicesFound):
            await api.create_websocket()

    handler.disconnect.assert_awaited_once()
    assert api.websocket_handler is None


async def test_create_websocket_clears_handler_when_connect_fails() -> None:
    api = AnovaApi(aiohttp.ClientSession(), "user", "pass")
    api.jwt = "jwt"
    api._firebase_jwt = "firebase"
    handler = AsyncMock()
    handler.connect.side_effect = WebsocketFailure("Failed to connect")
    with patch("anova_wifi.parser.AnovaWebsocketHandler", return_value=handler), patch(
        "anova_wifi.parser.asyncio.sleep", new=AsyncMock()
    ):
        with pytest.raises(WebsocketFailure):
            await api.create_websocket()

    handler.disconnect.assert_awaited_once()
    assert api.websocket_handler is None


async def test_create_websocket_keeps_handler_when_devices_found() -> None:
    api = AnovaApi(aiohttp.ClientSession(), "user", "pass")
    api.jwt = "jwt"
    api._firebase_jwt = "firebase"
    handler = AsyncMock()
    handler.devices = {"cooker_id": AsyncMock()}
    with patch("anova_wifi.parser.AnovaWebsocketHandler", return_value=handler), patch(
        "anova_wifi.parser.asyncio.sleep", new=AsyncMock()
    ):
        await api.create_websocket()

    handler.disconnect.assert_not_awaited()
    assert api.websocket_handler is handler
