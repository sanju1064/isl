"""Protocol and display-server tests.

These cover the failures that only appear in the field: a message split across
two TCP reads, a display that reboots mid-announcement, a display that dies
without reporting, and a second announcement arriving while the first plays.
"""

from __future__ import annotations

import sys
import threading
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))

from slvs import protocol
from slvs.protocol import LineReader, Message, ProtocolError
from slvs.server import AnnouncementServer

from mock_display import MockDisplay  # noqa: E402

PORT = 9310


def _payload(announcement_id: str = "ANN_TEST", duration: float = 1.0) -> dict:
    return {
        "announcement_id": announcement_id,
        "input": "train 12553 arriving platform 1",
        "sequence": ["/videos/train.mp4", "/videos/1.mp4"],
        "rendered_file": "/build/seq_test.mp4",
        "clip_count": 2,
        "duration": duration,
        "ready": True,
    }


# ----------------------------------------------------------------- protocol


def test_roundtrip():
    original = protocol.state("ANN_1", "playing", "single file")
    decoded = Message.decode(original.encode())
    assert decoded.type == "state"
    assert decoded["id"] == "ANN_1"
    assert decoded["state"] == "playing"


def test_unknown_state_is_rejected():
    with pytest.raises(ProtocolError):
        protocol.state("ANN_1", "dancing")


@pytest.mark.parametrize("bad", [b"", b"not json\n", b"[1,2,3]", b'{"no":"type"}'])
def test_malformed_messages_raise_rather_than_corrupt(bad):
    with pytest.raises(ProtocolError):
        Message.decode(bad)


def test_reader_reassembles_a_split_message():
    """The failure that survives a demo and breaks under load."""
    reader = LineReader()
    whole = protocol.announce(_payload()).encode()
    midpoint = len(whole) // 2

    assert reader.feed(whole[:midpoint]) == []       # nothing complete yet
    messages = reader.feed(whole[midpoint:])
    assert len(messages) == 1
    assert messages[0]["announcement_id"] == "ANN_TEST"


def test_reader_handles_several_messages_in_one_read():
    reader = LineReader()
    blob = protocol.ping().encode() + protocol.ack("A").encode() + protocol.pong().encode()
    assert [m.type for m in reader.feed(blob)] == ["ping", "ack", "pong"]


def test_reader_refuses_an_unterminated_flood():
    reader = LineReader()
    with pytest.raises(ProtocolError):
        reader.feed(b"x" * (protocol.MAX_LINE_BYTES + 1))


# ------------------------------------------------------------------- server


@pytest.fixture
def server():
    global PORT
    PORT += 1
    srv = AnnouncementServer("127.0.0.1", PORT, name="slvs/test")
    srv.start()
    yield srv
    srv.stop()
    time.sleep(0.1)


def _attach(server, name: str, realtime: bool = False) -> MockDisplay:
    display = MockDisplay("127.0.0.1", server.port, name, realtime=realtime, verbose=False)
    threading.Thread(target=display.run, daemon=True).start()
    for _ in range(50):
        if any(d["name"] == name for d in server.displays()):
            return display
        time.sleep(0.05)
    raise AssertionError(f"display {name} never registered")


def _wait(predicate, timeout: float = 5.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return False


def test_display_registers_with_its_capabilities(server):
    _attach(server, "PF1")
    display = server.displays()[0]
    assert display["name"] == "PF1"
    assert "rendered_file" in display["capabilities"]


def test_announcement_broadcasts_to_every_display(server):
    _attach(server, "PF1")
    _attach(server, "PF2")
    report = server.send(_payload())
    assert report["delivered"] == 2
    assert set(report["displays"]) == {"PF1", "PF2"}


def test_send_with_no_display_does_not_raise(server):
    """A station with a dead screen must still accept announcements."""
    report = server.send(_payload())
    assert report == {"delivered": 0, "queued": False, "displays": []}


def test_second_announcement_queues_behind_the_first(server):
    _attach(server, "PF1", realtime=True)
    server.send(_payload("ANN_A", duration=2.0))
    assert _wait(lambda: server.displays()[0]["state"] == "playing")

    report = server.send(_payload("ANN_B", duration=1.0))
    assert report["queued"] is True
    assert server.queue_depth == 1

    assert _wait(lambda: server.queue_depth == 0, timeout=8.0)
    assert _wait(lambda: server.displays()[0]["current_id"] == "ANN_B", timeout=8.0)


def test_reconnect_mid_announcement_resumes_at_the_offset(server):
    """A rebooting screen should catch up, not sit blank."""
    display = _attach(server, "PF1", realtime=True)
    server.send(_payload("ANN_LONG", duration=6.0))
    assert _wait(lambda: server.displays()[0]["state"] == "playing")

    time.sleep(1.5)
    display.sock.close()  # simulate the display dropping off
    assert _wait(lambda: not server.displays(), timeout=5.0)

    assert _wait(lambda: bool(server.displays()), timeout=8.0)
    assert _wait(
        lambda: "resumed at" in server.displays()[0]["detail"], timeout=8.0
    ), "reconnecting display was not sent the announcement in progress"


def test_a_dead_display_does_not_wedge_the_queue(server):
    display = _attach(server, "PF1", realtime=True)
    server.send(_payload("ANN_A", duration=30.0))
    assert _wait(lambda: server.displays()[0]["state"] == "playing")

    server.send(_payload("ANN_B", duration=1.0))
    assert server.queue_depth == 1

    display.stop()  # dies without ever reporting "finished"
    assert _wait(lambda: server.queue_depth == 0, timeout=8.0), "queue stalled on a dead display"


def test_preload_does_not_trigger_playback(server):
    display = _attach(server, "PF1")
    server.preload(_payload("ANN_CACHE"))
    assert _wait(lambda: bool(display.cache), timeout=5.0)
    assert display.playing is None
    assert server.displays()[0]["state"] == "idle"


def test_duplicate_announcement_is_not_replayed(server):
    display = _attach(server, "PF1")
    server.send(_payload("ANN_ONCE"))
    assert _wait(lambda: "ANN_ONCE" in display.seen, timeout=5.0)
    assert _wait(lambda: server.displays()[0]["state"] == "finished", timeout=5.0)

    before = len(display.received)
    server.send(_payload("ANN_ONCE"), queue=False)
    assert _wait(lambda: len(display.received) > before, timeout=5.0)
    time.sleep(0.4)
    assert display.playing is None


def test_targeted_send_reaches_only_one_display(server):
    _attach(server, "PF1")
    _attach(server, "PF2")
    report = server.send(_payload(), target="PF2")
    assert report["displays"] == ["PF2"]


def test_heartbeat_keeps_last_seen_current(server):
    _attach(server, "PF1")
    time.sleep(protocol.PROTOCOL_VERSION)  # >= 1s, enough for a ping cycle
    assert server.displays()[0]["last_seen_s"] < 20.0


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))
