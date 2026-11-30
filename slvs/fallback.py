"""Character-level fallback: fingerspell a word that has no clip of its own.

"vaishali" has no video, so it becomes V-A-I-S-H-A-L-I.

If one letter is missing the default is to refuse the whole word rather than
sign a partial spelling, because "VAISHAL" is a different (wrong) word to a
deaf passenger. Set `allow_partial` if a deployment prefers best effort.
"""

from __future__ import annotations

from pathlib import Path

from .index import VideoIndex
from .logging_setup import get_logger

log = get_logger("fallback")

Resolution = list[tuple[str, Path]]


def spell(
    token: str, index: VideoIndex, allow_partial: bool = False
) -> tuple[Resolution, list[str]]:
    """Return (clips, missing_characters) for a fingerspelled token."""
    clips: Resolution = []
    missing: list[str] = []

    for char in token:
        path = index.get(char)
        if path is None:
            missing.append(char)
            continue
        clips.append((char, path))

    if missing and not allow_partial:
        log.warning("cannot spell %r: no clip for %s", token, ",".join(sorted(set(missing))))
        return [], missing

    return clips, missing
