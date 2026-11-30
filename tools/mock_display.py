#!/usr/bin/env python3
"""A stand-in for the Unreal display.

It speaks the wire protocol exactly as the Unreal client is meant to: connects,
identifies itself, acknowledges announcements, reports loading/playing/finished,
answers pings, and reconnects when the link drops.

Use it to test the backend before Unreal exists, and afterwards to tell whether
a fault is in Python or in Unreal — run this against the same server and see
which one behaves differently.

    python tools/mock_display.py --name PF1-North
    python tools/mock_display.py --name PF2 --flaky   # drops the link at random
    python tools/mock_display.py --realtime           # honour clip durations
"""

from __future__ import annotations

import argparse
import random
import socket
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from slvs import protocol
from slvs.protocol import LineReader, Message, ProtocolError


class MockDisplay:
    def __init__(
        self,
        host: str,
        port: int,
        name: str,
        realtime: bool = False,
        flaky: bool = False,
        verbose: bool = True,
    ) -> None:
        self.host, self.port, self.name = host, port, name
        self.realtime = realtime
        self.flaky = flaky
        self.verbose = verbose
        self.sock: socket.socket | None = None
        self.cache: set[str] = set()
        self.seen: set[str] = set()
        self.playing: str | None = None
        self._stop = threading.Event()
        self.received: list[Message] = []

    def log(self, text: str) -> None:
        if self.verbose:
            print(f"[{self.name}] {text}", flush=True)

    # ----------------------------------------------------------- transport

    def send(self, message: Message) -> None:
        if self.sock is None:
            return
        try:
            self.sock.sendall(message.encode())
        except OSError as exc:
            self.log(f"send failed: {exc}")

    def run(self, retry: bool = True) -> None:
        while not self._stop.is_set():
            try:
                self._session()
            except OSError as exc:
                self.log(f"connection failed: {exc}")
            if not retry or self._stop.is_set():
                return
            self.log("reconnecting in 2s")
            time.sleep(2.0)

    def _session(self) -> None:
        self.sock = socket.create_connection((self.host, self.port), timeout=5.0)
        self.sock.settimeout(1.0)
        self.log(f"connected to {self.host}:{self.port}")
        self.send(
            protocol.client_hello(
                self.name, ["rendered_file", "rendered_url", "playlist", "preload"]
            )
        )
        reader = LineReader()
        started = time.time()
        try:
            while not self._stop.is_set():
                try:
                    chunk = self.sock.recv(65536)
                except socket.timeout:
                    if self.flaky and time.time() - started > random.uniform(8, 20):
                        self.log("simulating a dropped link")
                        return
                    continue
                if not chunk:
                    self.log("server closed the connection")
                    return
                for message in reader.feed(chunk):
                    self._handle(message)
        except ProtocolError as exc:
            self.log(f"protocol error: {exc}")
        finally:
            if self.sock:
                self.sock.close()
                self.sock = None

    # ------------------------------------------------------------ handlers

    def _handle(self, message: Message) -> None:
        self.received.append(message)
        kind = message.type

        if kind == "hello":
            self.log(f"server {message.get('server')} protocol v{message.get('protocol')}")

        elif kind == "ping":
            self.send(protocol.pong(message.get("t")))

        elif kind == "preload":
            source = self._source(message)
            self.cache.add(source or "")
            self.log(f"preloaded {message.get('announcement_id')} <- {source}")

        elif kind == "announce":
            threading.Thread(target=self._play, args=(message,), daemon=True).start()

        elif kind == "cancel":
            if self.playing == message.get("id"):
                self.log(f"cancelling {self.playing}")
                self.playing = None

        else:
            self.log(f"unknown message type {kind!r}")

    @staticmethod
    def _source(message: Message) -> str | None:
        """Prefer the single rendered file; fall back to the clip list."""
        for key in ("rendered_url", "rendered_file"):
            value = message.get(key)
            if value:
                return str(value)
        sequence = message.get("sequence") or []
        return str(sequence[0]) if sequence else None

    def _play(self, message: Message) -> None:
        announcement_id = str(message.get("announcement_id", "?"))

        resume = float(message.get("resume_offset") or 0.0)
        if announcement_id in self.seen and not resume:
            # Idempotency: a plain resend must not replay from zero. A resend
            # carrying resume_offset is a different thing — the server is telling
            # a display that just rebooted to join the announcement in progress —
            # so that one is honoured rather than deduplicated.
            self.log(f"already handled {announcement_id}, acking without replay")
            self.send(protocol.ack(announcement_id))
            return
        self.seen.add(announcement_id)

        source = self._source(message)
        self.send(protocol.ack(announcement_id))

        if not source:
            self.send(protocol.state(announcement_id, "error", "no playable source"))
            self.log(f"{announcement_id}: nothing to play")
            return

        mode = "single file" if message.get("rendered_file") or message.get("rendered_url") else "playlist"
        self.send(protocol.state(announcement_id, "loading", mode))
        cached = source in self.cache
        load_time = 0.02 if cached else 0.15
        time.sleep(load_time)

        offset = resume
        duration = float(message.get("duration") or 1.0)
        remaining = max(0.0, duration - offset)

        self.playing = announcement_id
        self.send(
            protocol.state(
                announcement_id,
                "playing",
                f"{mode}, {message.get('clip_count')} clips"
                + (f", resumed at {offset:.1f}s" if offset else "")
                + (", cached" if cached else ""),
            )
        )
        self.log(
            f"playing {announcement_id} ({mode}, {remaining:.1f}s"
            + (f", resumed at {offset:.1f}s" if offset else "")
            + ")"
        )

        time.sleep(remaining if self.realtime else min(remaining, 0.3))

        if self.playing == announcement_id:
            self.playing = None
            self.send(protocol.state(announcement_id, "finished"))
            self.log(f"finished {announcement_id}")

    def stop(self) -> None:
        self._stop.set()
        if self.sock:
            try:
                self.sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=9099)
    ap.add_argument("--name", default="MOCK-DISPLAY")
    ap.add_argument("--realtime", action="store_true", help="wait the real clip duration")
    ap.add_argument("--flaky", action="store_true", help="drop the link at random")
    args = ap.parse_args()

    display = MockDisplay(args.host, args.port, args.name, args.realtime, args.flaky)
    try:
        display.run()
    except KeyboardInterrupt:
        display.stop()
        print()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
