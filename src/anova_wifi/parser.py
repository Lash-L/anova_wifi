import asyncio
import logging
from collections.abc import Callable
from http import HTTPStatus

import aiohttp
from aiohttp import ClientConnectorError

from .exceptions import InvalidLogin, LoginUnreachable, NoDevicesFound, WebsocketFailure
from .websocket_handler import AnovaWebsocketHandler

_LOGGER = logging.getLogger(__name__)

# Found here - https://github.com/ammarzuberi/pyanova-api/blob/master/anova/AnovaCooker.py and personally confirmed.
ANOVA_FIREBASE_KEY = "AIzaSyDQiOP2fTR9zvFcag2kSbcmG9zPh6gZhHw"

DEVICE_DISCOVERY_WAIT = 5
FIREBASE_CREDENTIAL_ERRORS = {
    "EMAIL_NOT_FOUND",
    "INVALID_LOGIN_CREDENTIALS",
    "INVALID_PASSWORD",
    "USER_DISABLED",
}


class AnovaApi:
    """A class to handle communicating with the anova api to get devices"""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        username: str | None = None,
        password: str | None = None,
        *,
        personal_access_token: str | None = None,
        on_auth_error: Callable[[InvalidLogin], None] | None = None,
    ) -> None:
        """Creates an anova api class.

        Provide either a personal_access_token (see
        developer.anovaculinary.com/docs/devices/wifi/personal-access-tokens)
        or a username/password, not both. If supplied, on_auth_error is called
        when an established connection cannot recover because credentials were rejected.
        """
        if personal_access_token is not None:
            if username is not None or password is not None:
                raise ValueError(
                    "Provide either personal_access_token or username/password, not both."
                )
        elif username is None or password is None:
            raise ValueError(
                "Provide either personal_access_token, or both username and password."
            )
        self.session = session
        self.username = username
        self.password = password
        self._personal_access_token = personal_access_token
        self._on_auth_error = on_auth_error
        self.jwt: str | None = None
        self._firebase_jwt: str | None = None
        self.websocket_handler: AnovaWebsocketHandler | None = None
        self._websocket_lock = asyncio.Lock()
        self._websocket_close_task: asyncio.Task[None] | None = None
        self._websocket_generation = 0

    async def authenticate(self) -> bool:
        """Auth with Firebase server, or use the configured Personal Access Token directly."""
        if self._personal_access_token is not None:
            self._firebase_jwt = self._personal_access_token
            self.jwt = self._personal_access_token
            return True

        # Code loving yoinked from https://github.com/ammarzuberi/pyanova-api/blob/master/anova/AnovaCooker.py
        firebase_req_data = {
            "email": self.username,
            "password": self.password,
            "returnSecureToken": True,
        }
        try:
            firebase_req = await self.session.post(
                f"https://www.googleapis.com/identitytoolkit/v3/relyingparty/verifyPassword?key={ANOVA_FIREBASE_KEY}",
                json=firebase_req_data,
            )
        except ClientConnectorError as err:
            raise LoginUnreachable(
                "Failed to connect to Anova's firebase instance"
            ) from err
        firebase_token = await self._read_auth_token(firebase_req, "idToken")

        # Now authenticate with Anova using the Firebase ID token to get the JWT
        anova_auth_req = await self.session.post(
            "https://anovaculinary.io/authenticate",
            json={},
            headers={"firebase-token": firebase_token},
        )
        # Looks like this JWT is valid for an entire year...
        jwt = await self._read_auth_token(anova_auth_req, "jwt")

        self._firebase_jwt = firebase_token
        # Set the Anova JWT.
        self.jwt = jwt

        return True

    @staticmethod
    async def _read_auth_token(response: aiohttp.ClientResponse, key: str) -> str:
        """Distinguish rejected credentials from service and response failures."""
        status = response.status
        if status in (HTTPStatus.UNAUTHORIZED, HTTPStatus.FORBIDDEN):
            response.release()
            raise InvalidLogin("The authentication server rejected the credentials")
        if status >= HTTPStatus.BAD_REQUEST and status != HTTPStatus.BAD_REQUEST:
            response.release()
            raise LoginUnreachable(f"Authentication server returned HTTP {status}")
        try:
            data = await response.json()
        except (ValueError, aiohttp.ContentTypeError) as err:
            raise LoginUnreachable(
                "Invalid response from the authentication server"
            ) from err
        if not isinstance(data, dict):
            raise LoginUnreachable("Invalid response from the authentication server")
        if status == HTTPStatus.BAD_REQUEST:
            error = data.get("error")
            message = error.get("message") if isinstance(error, dict) else None
            if isinstance(message, str) and message in FIREBASE_CREDENTIAL_ERRORS:
                raise InvalidLogin("The authentication server rejected the credentials")
            raise LoginUnreachable(f"Authentication server returned HTTP {status}")
        token = data.get(key)
        if not isinstance(token, str) or not token:
            raise LoginUnreachable("Authentication response did not contain a token")
        return token

    async def _refresh_credentials(self) -> tuple[str, str]:
        """Reauthenticate and return the tokens for a reconnect attempt."""
        await self.authenticate()
        return self._websocket_credentials()

    def _websocket_credentials(self) -> tuple[str, str]:
        """Return the Firebase and Anova tokens once authenticated."""
        if self._firebase_jwt is None:
            raise WebsocketFailure("Firebase jwt was none.")
        if self.jwt is None:
            raise WebsocketFailure("jwt was none.")
        return self._firebase_jwt, self.jwt

    async def create_websocket(self) -> None:
        """Replace the connection and wait for device discovery."""
        self._websocket_credentials()
        self._websocket_generation += 1
        generation = self._websocket_generation
        handler = None
        try:
            async with self._websocket_lock:
                self._check_websocket_generation(generation)
                await self._close_websocket()
                self._check_websocket_generation(generation)
                token, jwt = self._websocket_credentials()
                handler = self.websocket_handler = AnovaWebsocketHandler(
                    firebase_jwt=token,
                    jwt=jwt,
                    session=self.session,
                    refresh_credentials=self._refresh_credentials,
                    on_auth_error=self._on_auth_error,
                )
            await handler.connect()
            await asyncio.sleep(DEVICE_DISCOVERY_WAIT)
            self._check_websocket_generation(generation)
            if not handler.devices:
                raise NoDevicesFound("No devices were found on the websocket.")
        except (Exception, asyncio.CancelledError):
            if handler is not None:
                async with self._websocket_lock:
                    if self.websocket_handler is handler:
                        await self._close_websocket()
            raise

    def _check_websocket_generation(self, generation: int) -> None:
        """Reject setup superseded by a later connection or shutdown request."""
        if generation != self._websocket_generation:
            raise WebsocketFailure("Websocket setup was superseded")

    async def disconnect_websocket(self) -> None:
        """Close the current connection and stop its reconnect attempts."""
        self._websocket_generation += 1
        async with self._websocket_lock:
            await self._close_websocket()

    async def _close_websocket(self) -> None:
        """Share cleanup under the lifecycle lock without cancelling it with a caller."""
        if (handler := self.websocket_handler) is None:
            return
        if self._websocket_close_task is None or self._websocket_close_task.done():
            self._websocket_close_task = asyncio.create_task(
                self._finish_websocket_close(handler)
            )
        await asyncio.shield(self._websocket_close_task)

    async def _finish_websocket_close(self, handler: AnovaWebsocketHandler) -> None:
        """Close the handler and clear the API reference before releasing it."""
        try:
            await handler.disconnect()
        finally:
            if self.websocket_handler is handler:
                self.websocket_handler = None
