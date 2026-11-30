"""ISL / gloss mapper and the lookup priority chain.

Priority, per token position:

    1. exact phrase clip      ("train number" -> train_number.mp4)
    2. exact word clip        ("attention"    -> attention.mp4)
    3. gloss rewrite          ("is"/"the" dropped, "plat" -> "platform")
    4. number handling        (12553 -> whole clip, else 1 2 5 5 3)
    5. character fallback     (vaishali -> V A I S H A L I)
    6. mark MISSING

Phrase matching is longest-first and greedy, so a three-word phrase clip beats
the two-word one which beats the single words.

The gloss layer is deliberately thin. ISL is not word-order-equivalent to
English and a real deployment needs a grammar pass here (topic-comment
reordering, dropped copulas, tense markers). That belongs in this module and
nothing downstream needs to know it happened.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path

from .config import Config
from .fallback import spell
from .index import VideoIndex
from .logging_setup import get_logger
from .numbers import resolve_number
from .tokenizer import is_number

log = get_logger("resolver")


class Status(str, Enum):
    FOUND = "FOUND"
    FALLBACK = "FALLBACK"
    MISSING = "MISSING"


@dataclass
class ResolvedToken:
    """One source token and whatever it turned into."""

    token: str
    status: Status
    strategy: str
    clips: list[Path] = field(default_factory=list)
    detail: str = ""

    @property
    def filenames(self) -> list[str]:
        return [p.name for p in self.clips]

    def to_dict(self) -> dict:
        return {
            "token": self.token,
            "status": self.status.value,
            "strategy": self.strategy,
            "clips": [str(p) for p in self.clips],
            "detail": self.detail,
        }


class GlossMap:
    """Synonyms, stopwords, and phrase rewrites loaded from JSON."""

    def __init__(
        self,
        synonyms: dict[str, str] | None = None,
        stopwords: set[str] | None = None,
        phrases: dict[str, list[str]] | None = None,
    ) -> None:
        self.synonyms = synonyms or {}
        self.stopwords = stopwords or set()
        self.phrases = phrases or {}

    @classmethod
    def load(cls, path: Path) -> "GlossMap":
        if not path.is_file():
            log.info("no gloss map at %s, using identity mapping", path)
            return cls()
        data = json.loads(path.read_text(encoding="utf-8"))
        gm = cls(
            synonyms={k.lower(): v.lower() for k, v in data.get("synonyms", {}).items()},
            stopwords={w.lower() for w in data.get("stopwords", [])},
            phrases={
                k.lower(): [t.lower() for t in v] for k, v in data.get("phrases", {}).items()
            },
        )
        log.info(
            "gloss map: %d synonyms, %d stopwords, %d phrase rewrites",
            len(gm.synonyms),
            len(gm.stopwords),
            len(gm.phrases),
        )
        return gm


class Resolver:
    def __init__(self, index: VideoIndex, gloss: GlossMap, config: Config) -> None:
        self.index = index
        self.gloss = gloss
        self.config = config

    # ------------------------------------------------------------- public

    def resolve(self, tokens: list[str]) -> list[ResolvedToken]:
        tokens = self._apply_phrase_rewrites(tokens)
        out: list[ResolvedToken] = []
        i = 0
        n = len(tokens)

        while i < n:
            token = tokens[i]

            if token in self.gloss.stopwords:
                out.append(
                    ResolvedToken(token, Status.FOUND, "stopword", [], "dropped by gloss map")
                )
                i += 1
                continue

            # 1. phrase clip, longest window first
            phrase_hit = self._match_phrase(tokens, i)
            if phrase_hit is not None:
                width, phrase, path = phrase_hit
                out.append(
                    ResolvedToken(phrase, Status.FOUND, "phrase", [path], f"{width} words")
                )
                i += width
                continue

            out.append(self._resolve_single(token))
            i += 1

        return out

    # ------------------------------------------------------------ internal

    def _apply_phrase_rewrites(self, tokens: list[str]) -> list[str]:
        """Rewrite English phrases into gloss token runs before lookup."""
        if not self.gloss.phrases:
            return tokens
        out: list[str] = []
        i = 0
        max_n = max(len(k.split()) for k in self.gloss.phrases)
        while i < len(tokens):
            for width in range(min(max_n, len(tokens) - i), 0, -1):
                key = " ".join(tokens[i : i + width])
                if key in self.gloss.phrases:
                    out.extend(self.gloss.phrases[key])
                    i += width
                    break
            else:
                out.append(tokens[i])
                i += 1
        return out

    def _match_phrase(self, tokens: list[str], i: int):
        upper = min(self.config.max_phrase_words, len(tokens) - i)
        for width in range(upper, 1, -1):
            phrase = " ".join(tokens[i : i + width])
            path = self.index.get(phrase)
            if path is not None:
                return width, phrase, path
        return None

    def _resolve_single(self, token: str) -> ResolvedToken:
        # Digits go to the number module first. Its own first rule is the
        # dedicated-clip lookup, so "12553.mp4 wins over 1-2-5-5-3" still holds
        # exactly as specified — but every number policy now lives in one place
        # instead of being shadowed by the generic word lookup, which is what
        # lets a deployment add a rule later without touching the resolver.
        if is_number(token):
            return self._resolve_number(token)

        # 2. exact word clip
        path = self.index.get(token)
        if path is not None:
            return ResolvedToken(token, Status.FOUND, "word", [path])

        # 3. gloss synonym, then retry as a word
        canonical = self.gloss.synonyms.get(token)
        if canonical and canonical != token:
            path = self.index.get(canonical)
            if path is not None:
                return ResolvedToken(
                    token, Status.FOUND, "gloss", [path], f"mapped to {canonical!r}"
                )
            if is_number(canonical):
                return self._resolve_number(canonical, source=token)
            token_for_fallback = canonical
        else:
            token_for_fallback = token

        # 5. character fallback
        clips, missing = spell(
            token_for_fallback, self.index, self.config.allow_partial_char_fallback
        )
        if clips and not missing:
            return ResolvedToken(
                token,
                Status.FALLBACK,
                "chars",
                [p for _, p in clips],
                " ".join(c.upper() for c, _ in clips),
            )
        if clips and missing:
            return ResolvedToken(
                token,
                Status.FALLBACK,
                "chars:partial",
                [p for _, p in clips],
                f"missing letters: {','.join(sorted(set(missing)))}",
            )

        # 6. nothing worked
        detail = (
            f"no clip, and letters missing: {','.join(sorted(set(missing)))}"
            if missing
            else "no clip and no letter clips"
        )
        log.warning("MISSING token %r (%s)", token, detail)
        return ResolvedToken(token, Status.MISSING, "none", [], detail)

    def _resolve_number(self, digits: str, source: str | None = None) -> ResolvedToken:
        label = source or digits
        result = resolve_number(digits, self.index)
        if result:
            rule, pairs = result
            status = Status.FOUND if rule == "whole_number" else Status.FALLBACK
            detail = (
                "dedicated clip"
                if rule == "whole_number"
                else " ".join(sub for sub, _ in pairs)
            )
            return ResolvedToken(
                label, status, f"number:{rule}", [p for _, p in pairs], detail
            )
        missing = ",".join(self.index.missing_digits())
        log.warning("MISSING number %r (digit clips missing: %s)", label, missing)
        return ResolvedToken(
            label, Status.MISSING, "number", [], f"digit clips missing: {missing}"
        )
