"""Outbound interface for Unreal Engine (Phase 6 groundwork).

Unreal receives a sequence that is already resolved: absolute paths, in order,
validated. It performs no tokenization, no fallback logic, and no directory
scanning, so the two halves can be developed and debugged independently.

Two transports are provided because both are useful:
  * write_payload  - drop JSON on disk, easiest to wire to a file watcher
  * TcpBridge      - newline-delimited JSON over a socket, for live triggering
"""

from __future__ import annotations

import json
import socket
from pathlib import Path

from .logging_setup import get_logger
from .media import probe
from .sequence import Sequence

log = get_logger("bridge")


def payload(
    seq: Sequence,
    rendered: Path | None = None,
    base_url: str | None = None,
    duration: float | None = None,
) -> dict:
    """Build the message a display receives.

    `rendered` is the single concatenated file. Prefer it: a display that gets
    one Media Source has no clip boundaries to get wrong. The clip list is still
    included so a display can fall back to a playlist, or preload individually.

    `base_url` produces an http URL for the rendered file, which is what a
    display on another machine needs — an absolute local path is meaningless
    across the network, and a silently-unopenable path is a blank screen.
    """
    data = {
        "announcement_id": seq.announcement_id,
        "input": seq.input_text,
        "sequence": [str(p) for p in seq.clips],
        "clip_count": seq.total,
        "ready": seq.ready,
    }
    if seq.grammar is not None:
        data["gloss"] = " ".join(g.upper() for g in seq.grammar.glosses)
    if seq.missing_tokens:
        data["missing"] = [t.token for t in seq.missing_tokens]

    if rendered is not None:
        data["rendered_file"] = str(rendered)
        if base_url:
            data["rendered_url"] = f"{base_url.rstrip('/')}/media?f={rendered.name}"
        if duration is None:
            info = probe(rendered)
            duration = info.duration if info.ok else None
    if duration:
        data["duration"] = round(float(duration), 3)
    return data


def write_payload(
    seq: Sequence,
    out_dir: Path,
    rendered: Path | None = None,
    base_url: str | None = None,
) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"{seq.announcement_id}.json"
    body = json.dumps(payload(seq, rendered, base_url), indent=2)
    path.write_text(body, encoding="utf-8")
    log.info("payload written to %s", path)
    return path


class TcpBridge:
    """One-shot sender for a display that listens instead of connecting.

    Prefer `slvs.server.AnnouncementServer` for anything permanent: it keeps the
    connection open, knows whether the display is alive, and can queue. This
    remains useful for scripted tests and for pushing to a listener you do not
    control.
    """

    def __init__(self, host: str = "127.0.0.1", port: int = 9099, timeout: float = 2.0) -> None:
        self.host, self.port, self.timeout = host, port, timeout

    def send(self, seq: Sequence, rendered: Path | None = None) -> bool:
        line = json.dumps(payload(seq, rendered)) + "\n"
        try:
            with socket.create_connection((self.host, self.port), self.timeout) as sock:
                sock.sendall(line.encode("utf-8"))
            log.info("sent %s to %s:%d", seq.announcement_id, self.host, self.port)
            return True
        except OSError as exc:
            log.error("bridge send failed: %s", exc)
            return False
