"""Sequence generation and validation.

The sequence object is the contract between the language half of the system and
the playback half. Once it is built and validated, playback (or Unreal) needs
nothing but a list of absolute paths — no NLP, no directory access, no guessing.
"""

from __future__ import annotations

import json
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from .config import Config
from .index import VideoIndex
from .logging_setup import get_logger
from .grammar import GrammarResult, ISLGrammar
from .resolver import GlossMap, ResolvedToken, Resolver, Status
from .tokenizer import tokenize

log = get_logger("sequence")


@dataclass
class Sequence:
    announcement_id: str
    input_text: str
    tokens: list[ResolvedToken]
    clips: list[Path]
    generation_ms: float
    lookup_ms: float
    ready: bool = False
    validation_errors: list[str] = field(default_factory=list)
    grammar: GrammarResult | None = None

    # ------------------------------------------------------------ summary

    @property
    def total(self) -> int:
        return len(self.clips)

    @property
    def missing_tokens(self) -> list[ResolvedToken]:
        return [t for t in self.tokens if t.status is Status.MISSING]

    @property
    def fallback_tokens(self) -> list[ResolvedToken]:
        return [t for t in self.tokens if t.status is Status.FALLBACK]

    @property
    def status_line(self) -> str:
        return "READY" if self.ready else "NOT READY"

    def to_dict(self, absolute: bool = True) -> dict:
        return {
            "announcement_id": self.announcement_id,
            "input": self.input_text,
            "sequence": [str(p) if absolute else p.name for p in self.clips],
            "tokens": [t.to_dict() for t in self.tokens],
            "gloss": (
                {
                    "english": " ".join(self.grammar.source_tokens),
                    "isl": " ".join(g.upper() for g in self.grammar.glosses),
                }
                if self.grammar
                else None
            ),
            "summary": {
                "clips": self.total,
                "available": self.total - len(self.validation_errors),
                "missing_tokens": [t.token for t in self.missing_tokens],
                "status": self.status_line,
                "generation_ms": round(self.generation_ms, 3),
                "lookup_ms": round(self.lookup_ms, 3),
            },
        }

    def to_json(self, absolute: bool = True, indent: int = 2) -> str:
        return json.dumps(self.to_dict(absolute), indent=indent)


class SequenceGenerator:
    def __init__(
        self,
        index: VideoIndex,
        gloss: GlossMap,
        config: Config,
        grammar: ISLGrammar | None = None,
    ) -> None:
        self.index = index
        self.config = config
        self.resolver = Resolver(index, gloss, config)
        self.grammar = grammar

    def generate(
        self,
        text: str,
        announcement_id: str | None = None,
        use_grammar: bool | None = None,
    ) -> Sequence:
        t0 = time.perf_counter()
        tokens = tokenize(text)

        apply_grammar = (
            self.config.grammar_enabled if use_grammar is None else use_grammar
        )
        grammar_result = None
        if apply_grammar and self.grammar is not None and self.grammar.active:
            grammar_result = self.grammar.apply(tokens)
            tokens = grammar_result.glosses

        t_lookup = time.perf_counter()
        resolved = self.resolver.resolve(tokens)
        lookup_ms = (time.perf_counter() - t_lookup) * 1000

        clips = [clip for token in resolved for clip in token.clips]
        generation_ms = (time.perf_counter() - t0) * 1000

        seq = Sequence(
            announcement_id=announcement_id or f"ANN_{uuid.uuid4().hex[:8].upper()}",
            input_text=text,
            tokens=resolved,
            clips=clips,
            generation_ms=generation_ms,
            lookup_ms=lookup_ms,
            grammar=grammar_result,
        )
        validate(seq)
        log.info(
            "%s: %d tokens -> %d clips in %.2f ms (%s)",
            seq.announcement_id,
            len(resolved),
            len(clips),
            generation_ms,
            seq.status_line,
        )
        return seq


def validate(seq: Sequence) -> Sequence:
    """Confirm every clip is on disk and non-empty before anything plays.

    A file that vanished between indexing and playback is exactly the failure
    that would otherwise strand a player mid-announcement.
    """
    errors: list[str] = []
    for path in seq.clips:
        if not path.is_file():
            errors.append(f"file not found: {path}")
        elif path.stat().st_size == 0:
            errors.append(f"empty file: {path}")

    seq.validation_errors = errors
    seq.ready = not errors and bool(seq.clips) and not seq.missing_tokens

    if errors:
        for e in errors:
            log.error("validation: %s", e)
    if seq.missing_tokens:
        log.warning(
            "validation: %d token(s) unresolved: %s",
            len(seq.missing_tokens),
            ", ".join(t.token for t in seq.missing_tokens),
        )
    return seq


def format_preview(seq: Sequence) -> str:
    """Human-readable preview for the console and the GUI."""
    lines = [f"Announcement: {seq.input_text}", f"ID: {seq.announcement_id}"]
    if seq.grammar is not None:
        lines.append(f"ISL gloss   : {' '.join(g.upper() for g in seq.grammar.glosses)}")
    lines.append("")

    width = max((len(t.token) for t in seq.tokens), default=8) + 2
    lines.append("TOKEN RESOLUTION")
    for tok in seq.tokens:
        mark = {"FOUND": "OK  ", "FALLBACK": "FB  ", "MISSING": "MISS"}[tok.status.value]
        detail = f"  ({tok.detail})" if tok.detail else ""
        lines.append(
            f"  {mark} {tok.token:<{width}} {tok.strategy:<20} "
            f"{' '.join(tok.filenames) or '-'}{detail}"
        )

    lines += ["", "CLIP SEQUENCE"]
    for i, path in enumerate(seq.clips, 1):
        lines.append(f"  {i:>3}. {path.name}")

    available = seq.total - len(seq.validation_errors)
    lines += [
        "",
        f"  {seq.total} clips",
        f"  {available} available",
        f"  {len(seq.missing_tokens)} missing",
        f"  {seq.status_line}",
    ]
    if seq.missing_tokens:
        lines.append("")
        lines.append("Missing video:")
        for tok in seq.missing_tokens:
            lines.append(f'  "{tok.token}"  - {tok.detail}')
    return "\n".join(lines)


def build(text: str, config: Config, announcement_id: str | None = None) -> Sequence:
    """Convenience one-shot builder; prefer reusing a SequenceGenerator."""
    index = VideoIndex(config.video_dir)
    index.build()
    gloss = GlossMap.load(config.gloss_map)
    grammar = ISLGrammar.load(config.grammar_rules)
    return SequenceGenerator(index, gloss, config, grammar).generate(text, announcement_id)
