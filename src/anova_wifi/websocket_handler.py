import asyncio
import json
import logging
import uuid
from asyncio import Future
from datetime import UTC, datetime
from typing import Any

from aiohttp import (
    ClientConnectionResetError,
    ClientSession,
    ClientWebSocketResponse,
    WebSocketError,
)

from . import CommandFailure, WebsocketFailure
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

# How long to wait for a RESPONSE to a sent command before raising CommandFailure.
COMMAND_TIMEOUT = 10


class AnovaWebsocketHandler:
    def __init__(self, firebase_jwt: str, jwt: str, session: ClientSession):
        self._firebase_jwt = firebase_jwt
        self.jwt = jwt
        self.session = session
        self.url = f"https://devices.anovaculinary.io/?token={self._firebase_jwt}&supportedAccessories=APC&platform=android"  # noqa
        self.devices: dict[str, APCWifiDevice] = {}
        self.ws: ClientWebSocketResponse | None = None
        self._message_listener: Future[None] | None = None
        # Requests awaiting a matching RESPONSE message, keyed by requestId.
        self._pending_commands: dict[str, Future[None]] = {}

    async def connect(self) -> None:
        try:
            self.ws = await self.session.ws_connect(
                self.url, heartbeat=WEBSOCKET_HEARTBEAT_SECONDS
            )
        except WebSocketError as ex:
            raise WebsocketFailure("Failed to connect to the websocket") from ex
        self._message_listener = asyncio.ensure_future(self.message_listener())

    async def disconnect(self) -> None:
        if self.ws is not None:
            await self.ws.close()
        if self._message_listener is not None:
            self._message_listener.cancel()

    @property
    def listener(self) -> Future[None] | None:
        """Return the currently-running message-listener task, if any.

        Callers (e.g. a Home Assistant integration trying to detect a dropped
        connection) await this task instead of reaching into _message_listener.
        """
        return self._message_listener

    async def send_command(
        self, command: AnovaCommand, payload: dict[str, Any]
    ) -> None:
        """Send a command and wait for the device to acknowledge it via RESPONSE."""
        if self.ws is None:
            raise WebsocketFailure(
                "Cannot send a command, the websocket is not connected."
            )
        request_id = str(uuid.uuid4())
        future: Future[None] = asyncio.get_event_loop().create_future()
        self._pending_commands[request_id] = future
        try:
            await self.ws.send_json(
                {"command": command.value, "requestId": request_id, "payload": payload}
            )
            await asyncio.wait_for(future, timeout=COMMAND_TIMEOUT)
        except asyncio.TimeoutError as ex:
            raise CommandFailure(
                f"Timed out waiting for a response to {command.value}"
            ) from ex
        except ClientConnectionResetError as ex:
            raise WebsocketFailure(
                "Websocket connection was lost while sending a command"
            ) from ex
        finally:
            self._pending_commands.pop(request_id, None)

    def on_message(self, message: dict[str, Any]) -> None:
        _LOGGER.debug("Found message %s", message)
        if message["command"] == AnovaCommand.EVENT_APC_WIFI_LIST:
            payload = message["payload"]
            for device in payload:
                if device["cookerId"] not in self.devices:
                    self.devices[device["cookerId"]] = APCWifiDevice(
                        cooker_id=device["cookerId"],
                        type=device["type"],
                        paired_at=device["pairedAt"],
                        name=device["name"],
                        send_command=self.send_command,
                    )
        elif message["command"] == AnovaCommand.EVENT_APC_STATE:
            cooker_id = message["payload"]["cookerId"]
            if cooker_id not in self.devices:
                pass
            device = self.devices[cooker_id]
            if "job" in message["payload"]["state"]:
                update = build_wifi_cooker_state_body(
                    message["payload"]["state"]
                ).to_apc_update()
            elif message["payload"]["type"] == "a3":
                update = build_a3_payload(message["payload"]["state"])
            elif message["payload"]["type"] in {"a6", "a7"}:
                update = build_a6_a7_payload(message["payload"]["state"])
            else:
                return
            device.last_update = update
            device.last_update_received_at = datetime.now(UTC)
            if device.update_listener is not None:
                device.update_listener(update)
        elif message["command"] == AnovaCommand.RESPONSE:
            self._resolve_pending_command(message)

    def _resolve_pending_command(self, message: dict[str, Any]) -> None:
        request_id = message.get("requestId")
        future = (
            self._pending_commands.get(request_id) if request_id is not None else None
        )
        if future is None or future.done():
            return
        payload = message.get("payload") or {}
        if payload.get("status") == "ok":
            future.set_result(None)
        else:
            future.set_exception(CommandFailure(f"Command was rejected: {payload}"))

    async def message_listener(self) -> None:
        if self.ws is not None:
            async for msg in self.ws:
                self.on_message(json.loads(msg.data))
