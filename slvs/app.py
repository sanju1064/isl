"""Application object: wires the modules together once and holds them open.

A station display announces the same trains all day, so the index, gloss map,
and resolver are built at startup and reused for every announcement. Nothing in
the request path touches the filesystem except the final validation stat().
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from pathlib import Path

from . import concat
from .config import CONFIG, Config
from .grammar import ISLGrammar
from .index import VideoIndex
from .logging_setup import get_logger, setup_logging
from .resolver import GlossMap
from .sequence import Sequence, SequenceGenerator

log = get_logger("app")


@dataclass
class Timings:
    """Per-request measurements, the numbers section 11 asks for."""

    sequence_generation_ms: float = 0.0
    lookup_ms: float = 0.0
    render_ms: float = 0.0
    render_cached: bool = False
    extras: dict = field(default_factory=dict)

    def report(self) -> str:
        lines = [
            "PERFORMANCE",
            f"  sequence generation   {self.sequence_generation_ms:.3f} ms",
            f"  video lookup          {self.lookup_ms:.3f} ms",
        ]
        if self.render_ms or self.render_cached:
            state = "cache hit" if self.render_cached else "rendered"
            lines.append(f"  concat render         {self.render_ms:.1f} ms ({state})")
        for key, value in self.extras.items():
            lines.append(f"  {key:<21} {value}")
        return "\n".join(lines)


class SequencerApp:
    def __init__(self, config: Config | None = None) -> None:
        self.config = config or CONFIG
        self.config.ensure_dirs()
        setup_logging(self.config.log_dir)

        self.index = VideoIndex(self.config.video_dir)
        self.index.build()
        if self.config.index_cache:
            self.index.save(self.config.index_cache)

        self.gloss = GlossMap.load(self.config.gloss_map)
        self.grammar = ISLGrammar.load(self.config.grammar_rules)
        self.generator = SequenceGenerator(
            self.index, self.gloss, self.config, self.grammar
        )
        self._warn_about_coverage()

    def _warn_about_coverage(self) -> None:
        """Fingerspelling only works if the alphabet is complete; say so early."""
        missing_digits = self.index.missing_digits()
        missing_letters = self.index.missing_letters()
        if missing_digits:
            log.warning("digit clips missing: %s", ",".join(missing_digits))
        if missing_letters:
            log.warning(
                "letter clips missing (%d): %s",
                len(missing_letters), ",".join(missing_letters),
            )

    # ----------------------------------------------------------- requests

    def build_sequence(
        self,
        text: str,
        announcement_id: str | None = None,
        use_grammar: bool | None = None,
    ) -> Sequence:
        return self.generator.generate(text, announcement_id, use_grammar)

    def render(self, seq: Sequence, force: bool = False) -> tuple[Path, Timings]:
        """Produce the single continuous file for a sequence."""
        timings = Timings(
            sequence_generation_ms=seq.generation_ms, lookup_ms=seq.lookup_ms
        )
        started = time.perf_counter()
        result = concat.render(seq.clips, self.config.build_dir, force=force)
        timings.render_ms = (time.perf_counter() - started) * 1000
        timings.render_cached = result.cached
        timings.extras["concat method"] = result.method
        return result.path, timings

    def reindex(self) -> None:
        """Pick up newly added clips without restarting the process."""
        self.index.build()
        self.index.save(self.config.index_cache)
