"""Announcement server.

Displays connect to Python, not the other way round. That direction matters: a
station display may reboot, lose its lease, or move to a different address, and
a client that reconnects on its own is far less operational trouble than a
server that has to rediscover it.

What the server is responsible for:

  * knowing which displays are alive, and saying so when one is not
  * queueing announcements so a second one does not interrupt a first
  * re-sending the current announcement to a display that reconnects mid-play,
    so a rebooting screen catches up instead of sitting blank
  * never blocking the caller on a slow or dead display

What it deliberately does NOT do: any language work. By the time a payload
reaches this module the sequence is resolved and validated.
"""

from __future__ import annotations

import socket
import threading
import time
from dataclasses import dataclass, field
from typing import Callable

from . import protocol
from .logging_setup import get_logger
from .protocol import LineReader, Message, ProtocolError

log = get_logger("server")

HEARTBEAT_SECONDS = 5.0
HEARTBEAT_TIMEOUT = 20.0
SEND_QUEUE_LIMIT = 32


@dataclass
class Display:
    """One connected client and everything known about it."""

    name: str
    address: str
    capabilities: list[str] = field(default_factory=list)
    connected_at: float = field(default_factory=time.time)
    last_seen: float = field(default_factory=time.time)
    state: str = "idle"
    current_id: str = ""
    detail: str = ""

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "address": self.address,
            "capabilities": self.capabilities,
            "state": self.state,
            "current_id": self.current_id,
            "detail": self.detail,
            "uptime_s": round(time.time() - self.connected_at, 1),
            "last_seen_s": round(time.time() - self.last_seen, 1),
        }


class _Client(threading.Thread):
    """One connection: a reader loop here, a writer loop on its own thread."""

    def __init__(self, sock: socket.socket, addr, server: "AnnouncementServer") -> None:
        super().__init__(daemon=True, name=f"display-{addr[0]}:{addr[1]}")
        self.sock = sock
        self.addr = addr
        self.server = server
        self.display = Display(name=f"{addr[0]}:{addr[1]}", address=f"{addr[0]}:{addr[1]}")
        self._out: list[Message] = []
        self._out_cv = threading.Condition()
        self._alive = threading.Event()
        self._alive.set()
        self._writer = threading.Thread(target=self._write_loop, daemon=True)

    # ---------------------------------------------------------------- send

    def send(self, message: Message) -> bool:
        """Queue a message. Never blocks the caller on a stalled socket."""
        with self._out_cv:
            if not self._alive.is_set():
                return False
            if len(self._out) >= SEND_QUEUE_LIMIT:
                log.error("%s send queue full; dropping connection", self.display.name)
                self.close()
                return False
            self._out.append(message)
            self._out_cv.notify()
        return True

    def _write_loop(self) -> None:
        while self._alive.is_set():
            with self._out_cv:
                while not self._out and self._alive.is_set():
                    self._out_cv.wait(timeout=1.0)
                if not self._alive.is_set():
                    return
                batch, self._out = self._out, []
            try:
                self.sock.sendall(b"".join(m.encode() for m in batch))
            except OSError as exc:
                log.info("%s write failed: %s", self.display.name, exc)
                self.close()
                return

    # ---------------------------------------------------------------- read

    def run(self) -> None:
        self._writer.start()
        self.send(protocol.server_hello(self.server.name))
        reader = LineReader()
        self.sock.settimeout(1.0)
        try:
            while self._alive.is_set():
                try:
                    chunk = self.sock.recv(65536)
                except socket.timeout:
                    if time.time() - self.display.last_seen > HEARTBEAT_TIMEOUT:
                        log.warning("%s heartbeat timeout", self.display.name)
                        break
                    continue
                except OSError as exc:
                    log.info("%s read failed: %s", self.display.name, exc)
                    break
                if not chunk:
                    break
                try:
                    for message in reader.feed(chunk):
                        self._handle(message)
                except ProtocolError as exc:
                    # A malformed peer is a bug to report, not a reason to die.
                    log.error("%s protocol error: %s", self.display.name, exc)
        finally:
            self.close()
            self.server._drop(self)

    def _handle(self, message: Message) -> None:
        self.display.last_seen = time.time()
        kind = message.type

        if kind == "hello":
            name = message.get("display")
            if name:
                self.display.name = str(name)
            self.display.capabilities = list(message.get("capabilities") or [])
            log.info(
                "display %r connected from %s (capabilities: %s)",
                self.display.name, self.display.address,
                ",".join(self.display.capabilities) or "none",
            )
            self.server._on_hello(self)

        elif kind == "state":
            self.display.state = str(message.get("state", "idle"))
            self.display.current_id = str(message.get("id", ""))
            self.display.detail = str(message.get("detail", ""))
            log.info(
                "display %r -> %s %s %s",
                self.display.name, self.display.state,
                self.display.current_id, self.display.detail,
            )
            if self.display.state in ("finished", "error"):
                self.server._on_finished(self, self.display.current_id)

        elif kind == "ack":
            log.debug("display %r acked %s", self.display.name, message.get("id"))

        elif kind == "pong":
            pass

        else:
            log.warning("display %r sent unknown type %r", self.display.name, kind)

    # --------------------------------------------------------------- close

    def close(self) -> None:
        if not self._alive.is_set():
            return
        self._alive.clear()
        with self._out_cv:
            self._out_cv.notify_all()
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            self.sock.close()
        except OSError:
            pass


class AnnouncementServer:
    def __init__(
        self,
        host: str = "0.0.0.0",
        port: int = 9099,
        name: str = "slvs",
        on_change: Callable[[], None] | None = None,
    ) -> None:
        self.host, self.port, self.name = host, port, name
        self._clients: list[_Client] = []
        self._lock = threading.RLock()
        self._sock: socket.socket | None = None
        self._stop = threading.Event()
        self._queue: list[dict] = []
        self._current: dict | None = None
        self._current_started: float = 0.0
        self._on_change = on_change

    # -------------------------------------------------------------- server

    def start(self) -> None:
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind((self.host, self.port))
        self._sock.listen(16)
        self._sock.settimeout(1.0)
        threading.Thread(target=self._accept_loop, daemon=True, name="accept").start()
        threading.Thread(target=self._heartbeat_loop, daemon=True, name="heartbeat").start()
        log.info("announcement server listening on %s:%d", self.host, self.port)

    def stop(self) -> None:
        self._stop.set()
        with self._lock:
            for client in list(self._clients):
                client.close()
            self._clients.clear()
        if self._sock:
            try:
                self._sock.close()
            except OSError:
                pass
        log.info("announcement server stopped")

    def _accept_loop(self) -> None:
        assert self._sock is not None
        while not self._stop.is_set():
            try:
                sock, addr = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            client = _Client(sock, addr, self)
            with self._lock:
                self._clients.append(client)
            client.start()

    def _heartbeat_loop(self) -> None:
        while not self._stop.is_set():
            time.sleep(HEARTBEAT_SECONDS)
            ping = protocol.ping()
            for client in self.clients():
                client.send(ping)

    # ------------------------------------------------------------ registry

    def clients(self) -> list[_Client]:
        with self._lock:
            return list(self._clients)

    def displays(self) -> list[dict]:
        return [c.display.to_dict() for c in self.clients()]

    def _drop(self, client: _Client) -> None:
        with self._lock:
            if client in self._clients:
                self._clients.remove(client)
        log.info("display %r disconnected", client.display.name)
        self._notify()
        # A display that dies mid-announcement must not wedge the queue.
        self._maybe_advance()

    def _on_hello(self, client: _Client) -> None:
        self._notify()
        # Catch-up: if an announcement is still within its own duration, a
        # display that just booted should join it rather than sit blank.
        with self._lock:
            current = self._current
            elapsed = time.time() - self._current_started
        if current:
            duration = float(current.get("duration") or 0.0)
            if duration and elapsed < duration:
                log.info(
                    "resending %s to reconnecting display %r (%.1fs into %.1fs)",
                    current.get("announcement_id"), client.display.name, elapsed, duration,
                )
                payload = dict(current)
                payload["resume_offset"] = round(elapsed, 3)
                client.send(protocol.announce(payload))

    def _notify(self) -> None:
        if self._on_change:
            try:
                self._on_change()
            except Exception:
                log.exception("on_change callback failed")

    # ------------------------------------------------------------- sending

    def send(self, payload: dict, target: str | None = None, queue: bool = True) -> dict:
        """Send an announcement. Returns a delivery report.

        `target` names one display; the default broadcasts to all of them.
        """
        recipients = [
            c for c in self.clients()
            if target is None or c.display.name == target
        ]
        if not recipients:
            log.warning(
                "no display connected%s; announcement %s not delivered",
                f" named {target!r}" if target else "", payload.get("announcement_id"),
            )
            return {"delivered": 0, "queued": False, "displays": []}

        with self._lock:
            busy = any(
                c.display.state in ("loading", "playing") for c in recipients
            )
            if busy and queue:
                self._queue.append(payload)
                log.info(
                    "queued %s behind the current announcement (%d waiting)",
                    payload.get("announcement_id"), len(self._queue),
                )
                return {"delivered": 0, "queued": True, "displays": []}

            self._current = payload
            self._current_started = time.time()

        message = protocol.announce(payload)
        delivered = [c.display.name for c in recipients if c.send(message)]
        log.info(
            "announcement %s sent to %d display(s)",
            payload.get("announcement_id"), len(delivered),
        )
        return {"delivered": len(delivered), "queued": False, "displays": delivered}

    def preload(self, payload: dict, target: str | None = None) -> int:
        """Ask displays to cache a file now so it is warm when it is needed."""
        message = protocol.announce(payload, preload_only=True)
        sent = 0
        for client in self.clients():
            if target is None or client.display.name == target:
                sent += bool(client.send(message))
        log.info("preload %s sent to %d display(s)", payload.get("announcement_id"), sent)
        return sent

    def cancel(self, announcement_id: str) -> int:
        message = protocol.cancel(announcement_id)
        return sum(bool(c.send(message)) for c in self.clients())

    def _on_finished(self, client: _Client, announcement_id: str) -> None:
        self._notify()
        self._maybe_advance()

    def _maybe_advance(self) -> None:
        """Send the next queued announcement once every display is free.

        `_current` is deliberately NOT cleared when the queue empties. It means
        "what is live right now", and a display that reboots needs to be able to
        ask that question after the disconnect that cleared it. `_on_hello`
        guards on the elapsed-versus-duration window instead, so a stale entry
        cannot cause a spurious replay.
        """
        with self._lock:
            if not self._queue:
                return
            still_busy = any(
                c.display.state in ("loading", "playing") for c in self.clients()
            )
            if still_busy:
                return
            payload = self._queue.pop(0)
        self.send(payload, queue=False)

    @property
    def queue_depth(self) -> int:
        with self._lock:
            return len(self._queue)
