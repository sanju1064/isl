"""Text normalization and tokenization.

Announcement text arrives with inconsistent case, punctuation, and glued
alphanumerics ("12553A", "PF-1"). This module turns it into a flat list of
lowercase tokens where a run of digits is always its own token, because digits
and words are resolved by completely different rules downstream.
"""

from __future__ import annotations

import re
import unicodedata

from .logging_setup import get_logger

log = get_logger("tokenizer")

# Punctuation that should simply disappear.
_STRIP_CHARS = re.compile(r"[.,;:!?\"'`()\[\]{}<>/\\|_*#@&+=~^%$]+")
_WHITESPACE = re.compile(r"\s+")
# Split a token wherever letters meet digits: "12553A" -> "12553", "A".
_ALNUM_RUN = re.compile(r"[0-9]+|[a-z]+")


def normalize_text(text: str) -> str:
    """Fold unicode, drop punctuation, lowercase, collapse whitespace."""
    text = unicodedata.normalize("NFKD", text)
    text = "".join(c for c in text if not unicodedata.combining(c))
    text = text.replace("-", " ").lower()
    text = _STRIP_CHARS.sub(" ", text)
    text = _WHITESPACE.sub(" ", text).strip()
    return text


def tokenize(text: str) -> list[str]:
    """Normalize then split into word / number tokens."""
    normalized = normalize_text(text)
    if not normalized:
        return []

    tokens: list[str] = []
    for chunk in normalized.split(" "):
        parts = _ALNUM_RUN.findall(chunk)
        if not parts:
            log.debug("dropping unmappable chunk %r", chunk)
            continue
        tokens.extend(parts)

    log.debug("tokenized %r -> %s", text, tokens)
    return tokens


def is_number(token: str) -> bool:
    return token.isdigit()
