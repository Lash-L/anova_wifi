import asyncio
import json
import logging
import uuid
from asyncio import Future
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from http import HTTPStatus
from typing import Any

from aiohttp import (
    ClientError,
    ClientSession,
    ClientWebSocketResponse,
    WebSocketError,
    WSMsgType,
    WSServerHandshakeError,
)

from .exceptions import AnovaException, CommandFailure, InvalidLogin, WebsocketFailure
from .web_socket_containers import (
    AnovaCommand,
    APCWifiDevice,
    build_a3_payload,
    build_a6_a7_payload,
    build_wifi_cooker_state_body,
)

_LOGGER = logging.getLogger(__name__)

# Anova's server never sends anything when a device is idle, so without a
# heartbeat aiohttp has no way to detect a connection that has died silently
# (e.g. a NAT/router timeout) instead of via a clean close frame.
WEBSOCKET_HEARTBEAT_SECONDS = 30
WEBSOCKET_URL = "https://devices.anovaculinary.io/"
RECONNECT_INITIAL_DELAY = 1
RECONNECT_MAX_DELAY = 60
RECONNECT_RESET_AFTER = 60

# Time allowed for both writing a command and receiving its RESPONSE.
COMMAND_TIMEOUT = 10


@dataclass
class _Connection:
    """Readiness and ownership of one connection supervisor."""

    ready: Future[None]
    waiters: int = 0
    claimed: bool = False
    stopping: bool = False

    def is_stopping(self) -> bool:
        """Check whether shutdown has been requested."""
        return self.stopping


class AnovaWebsocketHandler:
    def __init__(
        self,
        firebase_jwt: str,
        jwt: str,
        session: ClientSession,
        *,
        refresh_credentials: Callable[[], Awaitable[tuple[str, str]]] | None = None,
        on_auth_error: Callable[[InvalidLogin], None] | None = None,
    ) -> None:
        """Initialize credentials and optional refresh and rejection callbacks."""
        self._firebase_jwt = firebase_jwt
        self._refresh_credentials = refresh_credentials
        self._on_auth_error = on_auth_error
        self._auth_error: InvalidLogin | None = None
        self.jwt = jwt
        self.session = session
        self.url = WEBSOCKET_URL
        self.devices: dict[str, APCWifiDevice] = {}
        self.ws: ClientWebSocketResponse | None = None
        self._message_listener: asyncio.Task[None] | None = None
        self._connection: _Connection | None = None
        self._shutdown_task: asyncio.Task[None] | None = None
        # Requests awaiting a matching RESPONSE message, keyed by requestId.
        self._pending_commands: dict[str, Future[None]] = {}

    async def connect(self) -> None:
        """Wait for a live socket, sharing the handshake with other callers."""
        while self._shutdown_task is not None and not self._shutdown_task.done():
            await asyncio.shield(self._shutdown_task)
        if self._auth_error is not None:
            raise InvalidLogin(str(self._auth_error))
        loop = asyncio.get_running_loop()
        if self._message_listener is None or self._message_listener.done():
            self._connection = _Connection(loop.create_future())
            self._message_listener = asyncio.create_task(
                self._start_connection(self._connection)
            )
        connection = self._connection
        assert connection is not None
        connection.waiters += 1
        try:
            while True:
                ready = connection.ready
                await asyncio.shield(ready)
                if connection.is_stopping():
                    raise WebsocketFailure("The websocket was disconnected")
                if self.ws is not None and not self.ws.closed:
                    connection.claimed = True
                    return
                if connection.ready is ready:
                    connection.ready = loop.create_future()
        finally:
            connection.waiters -= 1
            if (
                connection is self._connection
                and not connection.claimed
                and not connection.waiters
                and self._message_listener is not None
                and not self._message_listener.done()
            ):
                await self.disconnect()

    async def _start_connection(self, connection: _Connection) -> None:
        """Own the socket from the initial handshake through reconnects."""
        try:
            self.ws = await self._open_socket()
            if connection.is_stopping():
                return
            connection.ready.set_result(None)
            await self._listen_and_reconnect(connection)
        except asyncio.CancelledError:
            raise
        except Exception as err:
            if not connection.ready.done():
                connection.ready.set_exception(err)
                connection.ready.exception()
            else:
                _LOGGER.exception("Anova websocket listener stopped unexpectedly")
        finally:
            connection.stopping = True
            if not connection.ready.done():
                connection.ready.set_exception(
                    WebsocketFailure("The websocket stopped")
                )
                connection.ready.exception()
            await self._close_socket()

    async def _open_socket(self) -> ClientWebSocketResponse:
        """Open a WebSocket with the current token and heartbeat enabled."""
        try:
            return await self.session.ws_connect(
                self.url,
                params={
                    "token": self._firebase_jwt,
                    "supportedAccessories": "APC",
                    "platform": "android",
                },
                heartbeat=WEBSOCKET_HEARTBEAT_SECONDS,
            )
        except WSServerHandshakeError as ex:
            if ex.status in (HTTPStatus.UNAUTHORIZED, HTTPStatus.FORBIDDEN):
                raise InvalidLogin("The websocket rejected the credentials") from ex
            raise WebsocketFailure("Failed to connect to the websocket") from ex
        except (ClientError, TimeoutError, WebSocketError) as ex:
            raise WebsocketFailure("Failed to connect to the websocket") from ex

    async def disconnect(self) -> None:
        """Stop reconnecting and close the socket even if the caller is cancelled."""
        if self._shutdown_task is None or self._shutdown_task.done():
            if self._connection is not None:
                self._connection.stopping = True
                self._connection.ready.cancel()
            if self._message_listener is not None:
                self._message_listener.cancel()
            self._shutdown_task = asyncio.create_task(self._finish_disconnect())
        await asyncio.shield(self._shutdown_task)

    async def _finish_disconnect(self) -> None:
        """Wait for the supervisor to stop before releasing connection ownership."""
        try:
            if self._message_listener is not None:
                await asyncio.gather(self._message_listener, return_exceptions=True)
            await self._close_socket()
        finally:
            self._message_listener = None
            self._connection = None

    async def _close_socket(self) -> None:
        """Fail pending commands before closing the socket."""
        for future in self._pending_commands.values():
            if not future.done():
                future.set_exception(WebsocketFailure("Websocket connection was lost"))
        if (ws := self.ws) is not None:
            self.ws = None
            await ws.close()

    async def _listen_and_reconnect(self, connection: _Connection) -> None:
        """Listen for updates and retry dropped connections with bounded backoff."""
        delay = RECONNECT_INITIAL_DELAY
        loop = asyncio.get_running_loop()
        while not connection.is_stopping():
            if self.ws is None:
                await asyncio.sleep(delay)
            if self.session.closed or connection.is_stopping():
                return
            if self.ws is None:
                delay = min(delay * 2, RECONNECT_MAX_DELAY)
                try:
                    if self._refresh_credentials is not None:
                        self._firebase_jwt, self.jwt = await self._refresh_credentials()
                    if connection.is_stopping():
                        return
                    self.ws = await self._open_socket()
                except InvalidLogin as err:
                    if connection.is_stopping():
                        return
                    self._auth_error = InvalidLogin(str(err))
                    connection.ready.set_exception(err)
                    connection.ready.exception()
                    if self._on_auth_error is not None:
                        self._on_auth_error(err)
                    else:
                        _LOGGER.warning(
                            "Anova credentials were rejected; reconnect stopped"
                        )
                    return
                except (AnovaException, ClientError, TimeoutError) as err:
                    _LOGGER.debug(
                        "Anova websocket reconnect failed: %s", type(err).__name__
                    )
                    continue
                if connection.is_stopping():
                    return
                connection.ready.set_result(None)

            connected_at = loop.time()
            try:
                await self.message_listener()
            except (ClientError, TimeoutError, WebSocketError) as err:
                _LOGGER.debug("Anova websocket read failed: %s", type(err).__name__)
            finally:
                if not connection.is_stopping() and connection.ready.done():
                    connection.ready = loop.create_future()
                await self._close_socket()
            if loop.time() - connected_at >= RECONNECT_RESET_AFTER:
                delay = RECONNECT_INITIAL_DELAY

    async def send_command(
        self, command: AnovaCommand, payload: dict[str, Any]
    ) -> None:
        """Send a command and wait for the device to acknowledge it via RESPONSE."""
        if (ws := self.ws) is None or ws.closed:
            raise WebsocketFailure(
                "Cannot send a command, the websocket is not connected."
            )
        request_id = str(uuid.uuid4())
        future: Future[None] = asyncio.get_running_loop().create_future()
        self._pending_commands[request_id] = future
        send = asyncio.create_task(
            ws.send_json(
                {"command": command.value, "requestId": request_id, "payload": payload}
            )
        )
        try:
            async with asyncio.timeout(COMMAND_TIMEOUT):
                done, _ = await asyncio.wait(
                    (send, future), return_when=asyncio.FIRST_COMPLETED
                )
                if future in done:
                    future.result()
                await send
                await future
        except asyncio.TimeoutError as ex:
            raise CommandFailure(
                f"Timed out waiting for a response to {command.value}"
            ) from ex
        except (ConnectionError, ClientError) as ex:
            raise WebsocketFailure(
                "Websocket connection was lost while sending a command"
            ) from ex
        finally:
            self._pending_commands.pop(request_id, None)
            if not future.done():
                future.cancel()
            elif not future.cancelled():
                future.exception()
            if not send.done():
                send.cancel()
            await asyncio.gather(send, return_exceptions=True)

    def on_message(self, message: dict[str, Any]) -> None:
        """Handle device discovery, state updates, and command responses."""
        _LOGGER.debug("Found message %s", message)
        if message["command"] == AnovaCommand.EVENT_APC_WIFI_LIST:
            payload = message.get("payload")
            if not isinstance(payload, list):
                return
            for device in payload:
                if not isinstance(device, dict) or not all(
                    isinstance(device.get(key), str)
                    for key in ("cookerId", "type", "pairedAt", "name")
                ):
                    continue
                if device["cookerId"] not in self.devices:
                    self.devices[device["cookerId"]] = APCWifiDevice(
                        cooker_id=device["cookerId"],
                        type=device["type"],
                        paired_at=device["pairedAt"],
                        name=device["name"],
                        send_command=self.send_command,
                    )
        elif message["command"] == AnovaCommand.EVENT_APC_STATE:
            try:
                payload = message["payload"]
                if (device := self.devices.get(payload["cookerId"])) is None:
                    return
                state = payload["state"]
                if "job" in state:
                    update = build_wifi_cooker_state_body(state).to_apc_update()
                elif payload["type"] == "a3":
                    update = build_a3_payload(state)
                elif payload["type"] in {"a6", "a7"}:
                    update = build_a6_a7_payload(state)
                else:
                    return
            except (
                AttributeError,
                KeyError,
                OverflowError,
                TypeError,
                ValueError,
            ) as err:
                _LOGGER.warning("Ignoring invalid Anova state: %s", type(err).__name__)
                return
            device.last_update = update
            device.last_update_received_at = datetime.now(UTC)
            if device.update_listener is not None:
                device.update_listener(update)
        elif message["command"] == AnovaCommand.RESPONSE:
            self._resolve_pending_command(message)

    def _resolve_pending_command(self, message: dict[str, Any]) -> None:
        """Complete the pending command that matches the response ID."""
        request_id = message.get("requestId")
        if not isinstance(request_id, str):
            return
        payload = message.get("payload")
        if not isinstance(payload, dict):
            return
        future = self._pending_commands.get(request_id)
        if future is None or future.done():
            return
        if payload.get("status") == "ok":
            future.set_result(None)
        else:
            future.set_exception(CommandFailure(f"Command was rejected: {payload}"))

    async def message_listener(self) -> None:
        """Dispatch JSON messages until the current socket closes or fails."""
        if self.ws is not None:
            async for msg in self.ws:
                if msg.type is WSMsgType.ERROR:
                    _LOGGER.debug("Anova websocket error: %s", type(msg.data).__name__)
                    return
                if msg.type not in (WSMsgType.TEXT, WSMsgType.BINARY):
                    continue
                try:
                    message = json.loads(msg.data)
                except (ValueError, TypeError):
                    _LOGGER.warning("Ignoring invalid JSON from the Anova websocket")
                    continue
                if isinstance(message, dict) and "command" in message:
                    self.on_message(message)
