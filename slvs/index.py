"""Video repository index.

The directory is scanned exactly once, at startup. Every lookup after that is a
dict hit, so a 200-token announcement costs microseconds of lookup rather than
hundreds of stat() calls while a player is trying to hold 30 fps.

Filename stems are folded to a canonical key:
    "Arriving.mp4"      -> "arriving"
    "train_number.mp4"  -> "train number"
    "Platform-No.mp4"   -> "platform no"

so that phrase clips can be named however the video team prefers.
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass
from pathlib import Path

from .config import VIDEO_EXTENSIONS
from .logging_setup import get_logger

log = get_logger("index")

_KEY_CLEAN = re.compile(r"[_\-\s]+")


def canonical_key(name: str) -> str:
    """Fold a filename stem or a phrase into the index key form."""
    return _KEY_CLEAN.sub(" ", name.strip().lower()).strip()


@dataclass
class IndexStats:
    files_scanned: int
    entries: int
    duplicates: int
    build_seconds: float


class VideoIndex:
    """In-memory, case-insensitive map from token/phrase to video path."""

    def __init__(self, video_dir: Path) -> None:
        self.video_dir = Path(video_dir)
        self._map: dict[str, Path] = {}
        self.stats: IndexStats | None = None

    # ---------------------------------------------------------------- build

    def build(self) -> IndexStats:
        started = time.perf_counter()
        if not self.video_dir.is_dir():
            raise FileNotFoundError(f"video directory not found: {self.video_dir}")

        self._map.clear()
        scanned = 0
        duplicates = 0

        for path in sorted(self.video_dir.rglob("*")):
            if not path.is_file() or path.suffix.lower() not in VIDEO_EXTENSIONS:
                continue
            scanned += 1
            key = canonical_key(path.stem)
            if not key:
                continue
            if key in self._map:
                duplicates += 1
                log.warning(
                    "duplicate key %r: keeping %s, ignoring %s",
                    key,
                    self._map[key].name,
                    path.name,
                )
                continue
            self._map[key] = path

        elapsed = time.perf_counter() - started
        self.stats = IndexStats(scanned, len(self._map), duplicates, elapsed)
        log.info(
            "indexed %d clips from %s in %.1f ms",
            len(self._map),
            self.video_dir,
            elapsed * 1000,
        )
        return self.stats

    # --------------------------------------------------------------- lookup

    def get(self, token: str) -> Path | None:
        return self._map.get(canonical_key(token))

    def has(self, token: str) -> bool:
        return canonical_key(token) in self._map

    def __len__(self) -> int:
        return len(self._map)

    def __contains__(self, token: object) -> bool:
        return isinstance(token, str) and self.has(token)

    def keys(self) -> list[str]:
        return sorted(self._map)

    def missing_digits(self) -> list[str]:
        return [d for d in "0123456789" if not self.has(d)]

    def missing_letters(self) -> list[str]:
        return [c for c in "abcdefghijklmnopqrstuvwxyz" if not self.has(c)]

    # ---------------------------------------------------------------- cache

    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "video_dir": str(self.video_dir),
            "entries": {k: str(v) for k, v in sorted(self._map.items())},
        }
        path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        log.debug("index cache written to %s", path)
