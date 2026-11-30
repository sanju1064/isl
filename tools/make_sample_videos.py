#!/usr/bin/env python3
"""Generate placeholder clips so the pipeline can be exercised without footage.

Each clip is a labelled colour card at the house profile. Deliberately mixed
capitalisation in the filenames, so case-insensitive lookup is actually tested.
A "12553.mp4" is *not* generated, so the digit-split path is exercised too.

    python tools/make_sample_videos.py --out videos
"""

from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
from pathlib import Path

WORDS = {
    "attention": ("#1b3a5c", 1.2),
    "train": ("#25543f", 1.0),
    "number": ("#5c3a1b", 0.9),
    "Arriving": ("#3f2554", 1.1),
    "Express": ("#54253f", 1.0),
    "platform": ("#1b5c58", 1.0),
    "departing": ("#4a4a1b", 1.1),
    "late": ("#6b2020", 0.9),
    "cancelled": ("#6b2020", 1.2),
    "not": ("#6b2020", 0.7),
    "station": ("#1b3f5c", 1.0),
    "coach": ("#3a2f1b", 0.9),
    "minute": ("#2f3a1b", 0.8),
    "hour": ("#2f3a1b", 0.8),
    "today": ("#404a55", 0.9),
}
FONT_CANDIDATES = [
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
    "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
    "C:/Windows/Fonts/arialbd.ttf",
]


def find_font() -> str | None:
    for path in FONT_CANDIDATES:
        if Path(path).is_file():
            return path
    return None


def make_clip(out: Path, label: str, colour: str, seconds: float,
              width: int, height: int, fps: int, font: str | None) -> bool:
    vf = [f"fps={fps}", "format=yuv420p"]
    if font:
        escaped = label.replace(":", r"\:").replace("'", r"\'")
        vf.insert(
            0,
            f"drawtext=fontfile={font}:text='{escaped}':fontcolor=white:"
            f"fontsize={height // 6}:x=(w-text_w)/2:y=(h-text_h)/2",
        )
    cmd = [
        "ffmpeg", "-y", "-v", "error",
        "-f", "lavfi", "-i", f"color=c={colour}:s={width}x{height}:d={seconds}:r={fps}",
        "-vf", ",".join(vf),
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
        "-g", str(fps), "-keyint_min", str(fps), "-an",
        "-movflags", "+faststart", str(out),
    ]
    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        print(f"  FAILED {out.name}: {result.stderr.strip()[:160]}", file=sys.stderr)
        return False
    return True


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", type=Path, default=Path("videos"))
    ap.add_argument("--width", type=int, default=1280)
    ap.add_argument("--height", type=int, default=720)
    ap.add_argument("--fps", type=int, default=30)
    ap.add_argument("--clean", action="store_true")
    args = ap.parse_args()

    if not shutil.which("ffmpeg"):
        print("ffmpeg not found on PATH", file=sys.stderr)
        return 1

    if args.clean and args.out.exists():
        shutil.rmtree(args.out)
    args.out.mkdir(parents=True, exist_ok=True)
    font = find_font()
    if font is None:
        print("no bold font found; clips will be plain colour cards")

    made = 0
    for word, (colour, seconds) in WORDS.items():
        made += make_clip(args.out / f"{word}.mp4", word.upper(), colour, seconds,
                          args.width, args.height, args.fps, font)
    for digit in "0123456789":
        made += make_clip(args.out / f"{digit}.mp4", digit, "#2b2b2b", 0.6,
                          args.width, args.height, args.fps, font)
    for letter in "ABCDEFGHIJKLMNOPQRSTUVWXYZ":
        made += make_clip(args.out / f"{letter}.mp4", letter, "#3a3a3a", 0.5,
                          args.width, args.height, args.fps, font)

    # One phrase clip, to exercise multi-word matching. Deliberately not a
    # phrase from the demo sentence, so the demo output stays word-for-word.
    made += make_clip(args.out / "next_station.mp4", "NEXT STATION", "#204060", 1.3,
                      args.width, args.height, args.fps, font)

    print(f"generated {made} clip(s) in {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
