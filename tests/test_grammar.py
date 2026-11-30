"""ISL grammar tests.

These assert the *transformations*, not the linguistics. The rules themselves
are unvalidated hypotheses (see slvs/grammar.py); what is tested here is that
the engine applies them faithfully and predictably, so that when a consultant
changes data/isl_grammar.json the effect is exactly what they intended.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from slvs.config import PROJECT_ROOT, Config
from slvs.grammar import ISLGrammar
from slvs.index import VideoIndex
from slvs.resolver import GlossMap
from slvs.sequence import SequenceGenerator
from slvs.tokenizer import tokenize

RULES = PROJECT_ROOT / "data" / "isl_grammar.json"
VIDEOS = PROJECT_ROOT / "videos"
DEMO = "Attention train number 12553 Vaishali Express arriving platform number 1"

needs_videos = pytest.mark.skipif(
    not (VIDEOS / "attention.mp4").is_file(),
    reason="run tools/make_sample_videos.py first",
)


@pytest.fixture(scope="module")
def grammar() -> ISLGrammar:
    return ISLGrammar.load(RULES)


def gloss(grammar: ISLGrammar, text: str) -> list[str]:
    return grammar.apply(tokenize(text)).glosses


def notes(grammar: ISLGrammar, text: str) -> list[str]:
    return [t.rule for t in grammar.apply(tokenize(text)).transformations]


# ------------------------------------------------------------------ ordering


def test_verb_moves_to_the_end(grammar):
    # The grammar layer emits glosses, not clips. 12553 is still one gloss here;
    # splitting it into digits is the resolver's job further down the pipeline.
    assert gloss(grammar, DEMO) == [
        "attention", "train", "12553",
        "vaishali", "express", "platform", "1", "arrive",
    ]


def test_location_precedes_the_verb(grammar):
    result = gloss(grammar, "train 12553 arriving platform 1")
    assert result.index("platform") < result.index("arrive")


def test_copula_and_articles_are_dropped(grammar):
    assert "is" not in gloss(grammar, "the train 12553 is arriving")
    assert "the" not in gloss(grammar, "the train 12553 is arriving")


def test_verb_is_uninflected(grammar):
    assert gloss(grammar, "train 12553 arrives")[-1] == "arrive"
    assert gloss(grammar, "train 12553 is departing")[-1] == "depart"


def test_negation_follows_the_predicate(grammar):
    result = gloss(grammar, "train 12553 is not arriving")
    assert result.index("arrive") < result.index("not")


def test_number_noun_is_not_signed(grammar):
    assert "number" not in gloss(grammar, "train number 12553 platform number 1")


def test_discourse_opener_stays_first(grammar):
    assert gloss(grammar, "attention train 12553 arriving")[0] == "attention"


# --------------------------------------------------------------------- time


def test_clock_time_is_fronted(grammar):
    result = gloss(grammar, "train 12553 arriving platform 4 at 5 30")
    assert result[:2] == ["5", "30"]
    assert result[-1] == "arrive"


def test_duration_is_not_fronted(grammar):
    """'30 minutes' modifies the predicate; fronting it would change the meaning."""
    result = gloss(grammar, "train 12553 running late by 30 minutes")
    assert result == ["train", "12553", "late", "30", "minute"]


def test_multiword_predicate_collapses_to_one_sign(grammar):
    assert gloss(grammar, "train 12553 running late").count("late") == 1


def test_deictic_time_is_fronted(grammar):
    assert gloss(grammar, "train 12553 arriving today")[0] == "today"


# ------------------------------------------------------------------- safety


def test_adjacent_digit_runs_are_flagged(grammar):
    """A clock time landing beside a train number must not pass silently."""
    result = grammar.apply(tokenize("12553 arriving at 5 30"))
    flagged = [t for t in result.transformations if t.rule == "digit_adjacency"]
    assert flagged, "two adjacent numbers were not reported as ambiguous"
    assert flagged[0].confidence == "low"


def test_unknown_words_stay_beside_their_head(grammar):
    """An unrecognised name must not be flung across the clause by the sort."""
    result = gloss(grammar, "train 12553 vaishali express arriving")
    assert result.index("vaishali") == result.index("express") - 1
    assert result.index("express") < result.index("arrive")


def test_every_transformation_is_explained(grammar):
    result = grammar.apply(tokenize(DEMO))
    assert result.transformations
    assert all(t.rule and t.detail for t in result.transformations)
    assert all(t.confidence in ("high", "medium", "low") for t in result.transformations)
    assert "ISL" in result.explain()


def test_missing_rules_file_is_a_no_op(tmp_path):
    empty = ISLGrammar.load(tmp_path / "absent.json")
    assert not empty.active
    assert empty.apply(["train", "12553"]).glosses == ["train", "12553"]


# ---------------------------------------------------------------- pipeline


@needs_videos
def _generator() -> SequenceGenerator:
    config = Config()
    index = VideoIndex(VIDEOS)
    index.build()
    return SequenceGenerator(
        index, GlossMap.load(config.gloss_map), config, ISLGrammar.load(RULES)
    )


@needs_videos
def test_grammar_is_off_by_default():
    """The verified literal output must not change unless asked."""
    seq = _generator().generate(DEMO)
    assert seq.grammar is None
    assert [p.name for p in seq.clips][:4] == [
        "attention.mp4", "train.mp4", "number.mp4", "1.mp4",
    ]


@needs_videos
def test_grammar_sequence_resolves_and_is_ready():
    seq = _generator().generate(DEMO, use_grammar=True)
    assert seq.ready
    assert seq.grammar is not None
    assert [p.name for p in seq.clips] == [
        "attention.mp4", "train.mp4",
        "1.mp4", "2.mp4", "5.mp4", "5.mp4", "3.mp4",
        "V.mp4", "A.mp4", "I.mp4", "S.mp4", "H.mp4", "A.mp4", "L.mp4", "I.mp4",
        "Express.mp4", "platform.mp4", "1.mp4", "Arriving.mp4",
    ]


@needs_videos
def test_grammar_glosses_reach_real_clips():
    """CANCEL must find cancelled.mp4 rather than fingerspelling."""
    seq = _generator().generate("train 12553 is cancelled", use_grammar=True)
    assert seq.clips[-1].name == "cancelled.mp4"
    assert seq.ready


@needs_videos
def test_grammar_pass_is_cheap():
    gen = _generator()
    gen.generate(DEMO, use_grammar=True)
    worst = max(gen.generate(DEMO, use_grammar=True).generation_ms for _ in range(20))
    assert worst < 20.0, f"generation with grammar took {worst:.2f} ms"


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))
