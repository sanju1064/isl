"""Wire protocol between the Python backend and display clients (Unreal).

Framing is newline-delimited JSON in both directions. That is deliberate: it is
the one format Unreal can read with FSocket and FJsonSerializer without pulling
in a WebSocket or gRPC dependency, and it is trivially debuggable with netcat
when a display at a station is misbehaving at 2am.

Direction and message types:

  server -> display
    hello      handshake, states the protocol version
    announce   play this now
    preload    fetch and cache this, do not play it yet
    cancel     stop the named announcement if it is playing
    ping       liveness probe

  display -> server
    hello      identifies the display and what it can play
    ack        announcement received
    state      loading / playing / finished / error
    pong       liveness response

Every message carries `type`. Announcements carry `id`, so a display that
receives a duplicate after a reconnect can ignore it rather than replaying.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from typing import Any

PROTOCOL_VERSION = 1

SERVER_TYPES = {"hello", "announce", "preload", "cancel", "ping"}
CLIENT_TYPES = {"hello", "ack", "state", "pong"}
PLAYBACK_STATES = {"loading", "playing", "finished", "error", "idle"}

MAX_LINE_BYTES = 1_000_000  # a malformed peer must not exhaust memory


class ProtocolError(Exception):
    pass


@dataclass
class Message:
    type: str
    data: dict[str, Any] = field(default_factory=dict)

    def __getitem__(self, key: str) -> Any:
        return self.data[key]

    def get(self, key: str, default: Any = None) -> Any:
        return self.data.get(key, default)

    def encode(self) -> bytes:
        payload = dict(self.data)
        payload["type"] = self.type
        payload.setdefault("t", round(time.time(), 3))
        line = json.dumps(payload, separators=(",", ":"))
        return line.encode("utf-8") + b"\n"

    @classmethod
    def decode(cls, line: bytes | str) -> "Message":
        if isinstance(line, bytes):
            if len(line) > MAX_LINE_BYTES:
                raise ProtocolError("message too large")
            try:
                line = line.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise ProtocolError(f"bad encoding: {exc}") from exc
        line = line.strip()
        if not line:
            raise ProtocolError("empty message")
        try:
            payload = json.loads(line)
        except json.JSONDecodeError as exc:
            raise ProtocolError(f"bad json: {exc}") from exc
        if not isinstance(payload, dict):
            raise ProtocolError("message must be an object")
        msg_type = payload.pop("type", None)
        if not isinstance(msg_type, str):
            raise ProtocolError("message has no type")
        return cls(msg_type, payload)


# ---------------------------------------------------------------- builders


def server_hello(server_name: str) -> Message:
    return Message("hello", {"protocol": PROTOCOL_VERSION, "server": server_name})


def client_hello(display: str, capabilities: list[str]) -> Message:
    return Message(
        "hello",
        {"protocol": PROTOCOL_VERSION, "display": display, "capabilities": capabilities},
    )


def announce(payload: dict, preload_only: bool = False) -> Message:
    return Message("preload" if preload_only else "announce", dict(payload))


def cancel(announcement_id: str) -> Message:
    return Message("cancel", {"id": announcement_id})


def ping() -> Message:
    return Message("ping", {})


def pong(sent_at: float | None = None) -> Message:
    return Message("pong", {"echo": sent_at} if sent_at is not None else {})


def ack(announcement_id: str) -> Message:
    return Message("ack", {"id": announcement_id})


def state(announcement_id: str, playback_state: str, detail: str = "") -> Message:
    if playback_state not in PLAYBACK_STATES:
        raise ProtocolError(f"unknown state {playback_state!r}")
    data = {"id": announcement_id, "state": playback_state}
    if detail:
        data["detail"] = detail
    return Message("state", data)


# ------------------------------------------------------------------ reader


class LineReader:
    """Reassembles newline-delimited messages from a byte stream.

    TCP does not preserve message boundaries, so a naive `recv().split(b"\\n")`
    loses data whenever a message straddles two packets. That failure is
    intermittent and load-dependent, which is exactly the sort of thing that
    survives a demo and breaks at a station.
    """

    def __init__(self) -> None:
        self._buffer = bytearray()

    def feed(self, chunk: bytes) -> list[Message]:
        self._buffer.extend(chunk)
        if len(self._buffer) > MAX_LINE_BYTES:
            self._buffer.clear()
            raise ProtocolError("unterminated message exceeded limit")

        messages: list[Message] = []
        while True:
            index = self._buffer.find(b"\n")
            if index < 0:
                break
            line = bytes(self._buffer[:index])
            del self._buffer[: index + 1]
            if line.strip():
                messages.append(Message.decode(line))
        return messages
