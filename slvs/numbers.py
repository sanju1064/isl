"""Number handling.

Rules are tried in registration order and the first one that returns clips wins.
Adding a new policy later (say, "speak 1200 as twelve hundred" or "read platform
numbers digit by digit but coach numbers as a whole") means appending a function
here; nothing else in the pipeline changes.

A rule receives the digit string and the index, and returns either a list of
(sub-token, path) pairs or None to pass.
"""

from __future__ import annotations

from pathlib import Path
from typing import Callable, Optional

from .index import VideoIndex
from .logging_setup import get_logger

log = get_logger("numbers")

Resolution = list[tuple[str, Path]]
NumberRule = Callable[[str, VideoIndex], Optional[Resolution]]

_RULES: list[tuple[str, NumberRule]] = []


def register(name: str) -> Callable[[NumberRule], NumberRule]:
    def decorator(fn: NumberRule) -> NumberRule:
        _RULES.append((name, fn))
        return fn

    return decorator


# ------------------------------------------------------------------- rules


@register("whole_number")
def _whole_number(token: str, index: VideoIndex) -> Optional[Resolution]:
    """A dedicated clip for the full number, e.g. 12553.mp4, always wins."""
    path = index.get(token)
    return [(token, path)] if path else None


@register("digit_split")
def _digit_split(token: str, index: VideoIndex) -> Optional[Resolution]:
    """Fingerspell the number one digit at a time: 12553 -> 1 2 5 5 3."""
    out: Resolution = []
    for digit in token:
        path = index.get(digit)
        if path is None:
            log.warning("digit clip missing for %r (in number %r)", digit, token)
            return None
        out.append((digit, path))
    return out


# ------------------------------------------------------------------ driver


def resolve_number(token: str, index: VideoIndex) -> tuple[str, Resolution] | None:
    """Return (rule_name, clips) for a digit token, or None if unresolvable."""
    for name, rule in _RULES:
        result = rule(token, index)
        if result:
            log.debug("number %r resolved by rule %r", token, name)
            return name, result
    return None


def rule_names() -> list[str]:
    return [name for name, _ in _RULES]
