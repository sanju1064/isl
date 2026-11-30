"""Render a sequence into a single continuous file.

This is the strongest guarantee the system can give: if the clips are one file,
there is no boundary left for a player to stumble on. With `-c copy` it is a
remux, not a re-encode, so it costs single-digit milliseconds per clip.

Results are cached by a hash of the clip list plus each file's mtime and size,
so the second time the same train is announced the render is skipped entirely.
"""

from __future__ import annotations

import hashlib
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

from .logging_setup import get_logger

log = get_logger("concat")


@dataclass
class ConcatResult:
    path: Path
    cached: bool
    method: str  # "copy" | "reencode"
    elapsed_ms: float


def sequence_hash(clips: list[Path]) -> str:
    h = hashlib.sha1()
    for clip in clips:
        h.update(str(clip).encode("utf-8"))
        try:
            stat = clip.stat()
            h.update(f"{stat.st_mtime_ns}:{stat.st_size}".encode())
        except OSError:
            h.update(b"missing")
    return h.hexdigest()[:16]


def _write_list_file(clips: list[Path], list_path: Path) -> None:
    lines = []
    for clip in clips:
        # ffmpeg's concat demuxer wants single quotes escaped this way.
        safe = str(clip.resolve()).replace("'", r"'\''")
        lines.append(f"file '{safe}'")
    list_path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def render(
    clips: list[Path],
    build_dir: Path,
    force: bool = False,
    with_audio: bool = False,
) -> ConcatResult:
    """Concatenate clips into build_dir/seq_<hash>.mp4."""
    if not clips:
        raise ValueError("cannot render an empty sequence")

    build_dir.mkdir(parents=True, exist_ok=True)
    digest = sequence_hash(clips)
    out = build_dir / f"seq_{digest}.mp4"

    if out.is_file() and out.stat().st_size > 0 and not force:
        log.info("concat cache hit: %s", out.name)
        return ConcatResult(out, cached=True, method="cache", elapsed_ms=0.0)

    list_path = build_dir / f"seq_{digest}.txt"
    _write_list_file(clips, list_path)

    started = time.perf_counter()
    copy_cmd = [
        "ffmpeg", "-y", "-v", "error",
        "-f", "concat", "-safe", "0", "-i", str(list_path),
        "-c", "copy", "-movflags", "+faststart", str(out),
    ]
    result = subprocess.run(copy_cmd, capture_output=True, text=True)
    method = "copy"

    if result.returncode != 0:
        log.warning(
            "stream-copy concat failed (%s); falling back to re-encode",
            result.stderr.strip()[:160],
        )
        method = "reencode"
        inputs: list[str] = []
        for clip in clips:
            inputs += ["-i", str(clip)]
        if with_audio:
            chain = "".join(f"[{i}:v][{i}:a]" for i in range(len(clips)))
            filt = f"{chain}concat=n={len(clips)}:v=1:a=1[v][a]"
            maps = ["-map", "[v]", "-map", "[a]", "-c:a", "aac", "-ar", "48000"]
        else:
            chain = "".join(f"[{i}:v]" for i in range(len(clips)))
            filt = f"{chain}concat=n={len(clips)}:v=1:a=0[v]"
            maps = ["-map", "[v]", "-an"]
        cmd = (
            ["ffmpeg", "-y", "-v", "error"] + inputs
            + ["-filter_complex", filt] + maps
            + ["-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
               "-pix_fmt", "yuv420p", "-movflags", "+faststart", str(out)]
        )
        result = subprocess.run(cmd, capture_output=True, text=True)
        if result.returncode != 0:
            raise RuntimeError(f"concat failed: {result.stderr.strip()[:300]}")

    elapsed_ms = (time.perf_counter() - started) * 1000
    log.info("concat (%s) produced %s in %.1f ms", method, out.name, elapsed_ms)
    return ConcatResult(out, cached=False, method=method, elapsed_ms=elapsed_ms)


def prune_cache(build_dir: Path, keep: int = 50) -> int:
    """Keep the newest N rendered sequences; a kiosk runs for months."""
    files = sorted(
        build_dir.glob("seq_*.mp4"), key=lambda p: p.stat().st_mtime, reverse=True
    )
    removed = 0
    for stale in files[keep:]:
        stale.unlink(missing_ok=True)
        stale.with_suffix(".txt").unlink(missing_ok=True)
        removed += 1
    if removed:
        log.info("pruned %d cached sequence(s)", removed)
    return removed
