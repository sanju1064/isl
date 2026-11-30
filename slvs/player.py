"""Seamless playback.

The trap in the brief's own sketch is the phrase "open video 1 / close video 1 /
open video 2": any design where a *player* is torn down and rebuilt per clip has
a visible seam, and swapping between two players just moves the seam into the
window compositor, where it shows up as a flicker on some machines and not
others. That is the worst kind of bug for a public installation.

So the seam is removed instead of hidden. There is exactly one window and one
display loop for the whole announcement. Decoding happens on a background
thread that walks the clip list and pushes frames into a bounded queue; the
display loop pops frames on a fixed clock and never learns where one clip ended
and the next began. The queue is the double buffer, held at frame granularity
rather than file granularity.

Two extra guards:

* The decoder opens clip N+1 while clip N is still being read (`_Prefetcher`),
  so file-open latency never reaches the queue.
* The display loop will not start until the queue has filled, so the first
  transition is no more expensive than the hundredth.

Every inter-frame interval is timed, and the interval that straddles a clip
boundary is reported separately as the transition cost. If that number matches
the ordinary frame interval, the join is by definition imperceptible.
"""

from __future__ import annotations

import queue
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

import cv2

from .logging_setup import get_logger

log = get_logger("player")

_SENTINEL = object()


@dataclass
class Frame:
    image: object
    clip_index: int
    is_first_of_clip: bool


@dataclass
class PlaybackStats:
    clips: int = 0
    frames_shown: int = 0
    frames_dropped: int = 0
    startup_ms: float = 0.0
    total_seconds: float = 0.0
    steady_ms: list[float] = field(default_factory=list)
    transitions_ms: list[float] = field(default_factory=list)
    buffer_starvations: int = 0
    aborted: bool = False

    @staticmethod
    def _mean(values: list[float]) -> float:
        return sum(values) / len(values) if values else 0.0

    @staticmethod
    def _pct(values: list[float], p: float) -> float:
        if not values:
            return 0.0
        ordered = sorted(values)
        idx = min(len(ordered) - 1, int(round(p * (len(ordered) - 1))))
        return ordered[idx]

    def report(self) -> str:
        lines = [
            "PLAYBACK REPORT",
            f"  clips played          {self.clips}",
            f"  frames shown          {self.frames_shown}",
            f"  frames dropped        {self.frames_dropped}",
            f"  buffer starvations    {self.buffer_starvations}",
            f"  startup (preload)     {self.startup_ms:.1f} ms",
            f"  total playback        {self.total_seconds:.2f} s",
            f"  mean frame interval   {self._mean(self.steady_ms):.2f} ms",
            f"  mean transition       {self._mean(self.transitions_ms):.2f} ms",
            f"  worst transition      {max(self.transitions_ms, default=0.0):.2f} ms",
            f"  p95 transition        {self._pct(self.transitions_ms, 0.95):.2f} ms",
        ]
        return "\n".join(lines)

    def to_dict(self) -> dict:
        return {
            "clips": self.clips,
            "frames_shown": self.frames_shown,
            "frames_dropped": self.frames_dropped,
            "mean_frame_interval_ms": round(self._mean(self.steady_ms), 3),
            "buffer_starvations": self.buffer_starvations,
            "startup_ms": round(self.startup_ms, 2),
            "total_seconds": round(self.total_seconds, 3),
            "mean_transition_ms": round(self._mean(self.transitions_ms), 3),
            "worst_transition_ms": round(max(self.transitions_ms, default=0.0), 3),
        }


class _Prefetcher:
    """Opens the next capture on a side thread so the decoder never waits."""

    def __init__(self) -> None:
        self._result: cv2.VideoCapture | None = None
        self._thread: threading.Thread | None = None
        self._path: Path | None = None

    def start(self, path: Path) -> None:
        self._path = path
        self._result = None

        def _open() -> None:
            cap = cv2.VideoCapture(str(path))
            self._result = cap if cap.isOpened() else None

        self._thread = threading.Thread(target=_open, daemon=True)
        self._thread.start()

    def take(self, path: Path) -> cv2.VideoCapture | None:
        if self._thread is not None and self._path == path:
            self._thread.join()
            cap, self._result, self._thread, self._path = self._result, None, None, None
            return cap
        cap = cv2.VideoCapture(str(path))
        return cap if cap.isOpened() else None


class SeamlessPlayer:
    """Plays a clip list as one uninterrupted stream of frames."""

    def __init__(
        self,
        width: int = 1280,
        height: int = 720,
        prefetch_frames: int = 90,
        fps: float | None = None,
        window_name: str = "Sign Announcement",
        fullscreen: bool = False,
    ) -> None:
        self.width = width
        self.height = height
        self.fps = fps
        self.window_name = window_name
        self.fullscreen = fullscreen
        self._queue: queue.Queue = queue.Queue(maxsize=prefetch_frames)
        self._stop = threading.Event()
        self._decoder_error: str | None = None

    # ------------------------------------------------------------- decoder

    def _decode_loop(self, clips: list[Path]) -> None:
        prefetcher = _Prefetcher()
        try:
            if clips:
                prefetcher.start(clips[0])

            for i, clip in enumerate(clips):
                if self._stop.is_set():
                    break
                cap = prefetcher.take(clip)
                if cap is None:
                    log.error("cannot open %s, skipping", clip)
                    continue

                # Queue the next file for opening while this one decodes.
                if i + 1 < len(clips):
                    prefetcher.start(clips[i + 1])

                first = True
                while not self._stop.is_set():
                    ok, image = cap.read()
                    if not ok:
                        break
                    if (image.shape[1], image.shape[0]) != (self.width, self.height):
                        image = cv2.resize(
                            image, (self.width, self.height), interpolation=cv2.INTER_AREA
                        )
                    self._put(Frame(image, i, first))
                    first = False
                cap.release()
        except Exception as exc:  # a decode fault must not take the app down
            self._decoder_error = f"{type(exc).__name__}: {exc}"
            log.exception("decoder thread failed")
        finally:
            self._put(_SENTINEL)

    def _put(self, item: object) -> None:
        while not self._stop.is_set():
            try:
                self._queue.put(item, timeout=0.1)
                return
            except queue.Full:
                continue

    # ------------------------------------------------------------ playback

    def play(self, clips: list[Path], headless: bool = False) -> PlaybackStats:
        stats = PlaybackStats()
        if not clips:
            return stats

        frame_interval = 1.0 / (self.fps or self._detect_fps(clips[0]))
        self._stop.clear()
        decoder = threading.Thread(target=self._decode_loop, args=(clips,), daemon=True)

        started = time.perf_counter()
        decoder.start()

        # Fill the buffer before the first frame is shown.
        target_fill = max(1, min(self._queue.maxsize // 2, 30))
        while self._queue.qsize() < target_fill and decoder.is_alive():
            time.sleep(0.002)
        stats.startup_ms = (time.perf_counter() - started) * 1000

        if not headless:
            cv2.namedWindow(self.window_name, cv2.WINDOW_NORMAL)
            if self.fullscreen:
                cv2.setWindowProperty(
                    self.window_name, cv2.WND_PROP_FULLSCREEN, cv2.WINDOW_FULLSCREEN
                )
            else:
                cv2.resizeWindow(self.window_name, self.width, self.height)

        play_start = time.perf_counter()
        next_deadline = play_start
        last_shown: float | None = None
        seen_clips: set[int] = set()

        try:
            while True:
                try:
                    item = self._queue.get(timeout=5.0)
                except queue.Empty:
                    stats.buffer_starvations += 1
                    log.error("buffer starved; ending playback")
                    stats.aborted = True
                    break

                if item is _SENTINEL:
                    break

                frame: Frame = item  # type: ignore[assignment]
                next_deadline += frame_interval

                now = time.perf_counter()
                slack = next_deadline - now
                if slack > 0:
                    # Sleep most of the wait, then spin: sleep() alone overshoots
                    # by enough to show up as jitter at 30 fps.
                    if slack > 0.003:
                        time.sleep(slack - 0.002)
                    while time.perf_counter() < next_deadline:
                        pass
                elif slack < -frame_interval:
                    # Running behind: drop this frame instead of accumulating lag.
                    stats.frames_dropped += 1
                    continue

                if not headless:
                    cv2.imshow(self.window_name, frame.image)
                    if cv2.waitKey(1) & 0xFF in (27, ord("q")):
                        stats.aborted = True
                        break

                shown = time.perf_counter()
                if last_shown is not None:
                    interval = (shown - last_shown) * 1000
                    if frame.is_first_of_clip and frame.clip_index > 0:
                        stats.transitions_ms.append(interval)
                    else:
                        stats.steady_ms.append(interval)
                last_shown = shown

                stats.frames_shown += 1
                seen_clips.add(frame.clip_index)
        finally:
            self._stop.set()
            self._drain()
            decoder.join(timeout=2.0)
            if not headless:
                cv2.destroyWindow(self.window_name)
                cv2.waitKey(1)

        stats.total_seconds = time.perf_counter() - play_start
        stats.clips = len(seen_clips)
        if self._decoder_error:
            log.error("decoder reported: %s", self._decoder_error)
        log.info(
            "playback finished: %d frames, %d clips, worst transition %.2f ms",
            stats.frames_shown, stats.clips, max(stats.transitions_ms, default=0.0),
        )
        return stats

    def stop(self) -> None:
        self._stop.set()

    def _drain(self) -> None:
        while True:
            try:
                self._queue.get_nowait()
            except queue.Empty:
                return

    @staticmethod
    def _detect_fps(path: Path, default: float = 30.0) -> float:
        cap = cv2.VideoCapture(str(path))
        fps = cap.get(cv2.CAP_PROP_FPS) if cap.isOpened() else 0.0
        cap.release()
        return fps if 1.0 < fps < 240.0 else default
