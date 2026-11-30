"""Pipeline tests.

Run with:  python -m pytest tests -q   (or: python tests/test_pipeline.py)

The video-touching tests skip themselves when `videos/` has not been generated,
so the language half of the suite still runs on a machine without ffmpeg.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from slvs.config import Config, PROJECT_ROOT
from slvs.index import VideoIndex, canonical_key
from slvs.resolver import GlossMap, Resolver, Status
from slvs.sequence import SequenceGenerator, validate
from slvs.tokenizer import normalize_text, tokenize

VIDEOS = PROJECT_ROOT / "videos"
needs_videos = pytest.mark.skipif(
    not (VIDEOS / "attention.mp4").is_file(),
    reason="run tools/make_sample_videos.py first",
)
DEMO = "Attention train number 12553 Vaishali Express arriving platform number 1"


# ------------------------------------------------------------------ tokenizer


def test_normalize_strips_punctuation_and_case():
    assert normalize_text("Attention!  Train  No. 12553.") == "attention train no 12553"


def test_tokenize_splits_glued_alphanumerics():
    assert tokenize("PF-3 coach S12") == ["pf", "3", "coach", "s", "12"]


def test_tokenize_handles_empty_and_symbol_only_input():
    assert tokenize("") == []
    assert tokenize("!!! ***") == []


def test_canonical_key_folds_separators():
    assert canonical_key("Train_Number") == "train number"
    assert canonical_key("  Platform-No  ") == "platform no"


# ---------------------------------------------------------------------- index


@needs_videos
def test_index_is_case_insensitive():
    index = VideoIndex(VIDEOS)
    index.build()
    assert index.get("arriving").name == "Arriving.mp4"
    assert index.get("ARRIVING") == index.get("arriving")
    assert index.get("z").name == "Z.mp4"


@needs_videos
def test_index_has_full_alphabet_and_digits():
    index = VideoIndex(VIDEOS)
    index.build()
    assert index.missing_digits() == []
    assert index.missing_letters() == []


@needs_videos
def test_index_lookup_does_not_hit_disk_after_build(monkeypatch):
    index = VideoIndex(VIDEOS)
    index.build()

    def explode(*_args, **_kwargs):
        raise AssertionError("filesystem touched during lookup")

    monkeypatch.setattr(Path, "is_file", explode)
    monkeypatch.setattr(Path, "exists", explode)
    assert index.get("train") is not None


# ------------------------------------------------------------------- resolver


def _generator() -> SequenceGenerator:
    config = Config()
    index = VideoIndex(VIDEOS)
    index.build()
    return SequenceGenerator(index, GlossMap.load(config.gloss_map), config)


@needs_videos
def test_demo_sentence_matches_specified_output():
    seq = _generator().generate(DEMO)
    assert [p.name for p in seq.clips] == [
        "attention.mp4", "train.mp4", "number.mp4",
        "1.mp4", "2.mp4", "5.mp4", "5.mp4", "3.mp4",
        "V.mp4", "A.mp4", "I.mp4", "S.mp4", "H.mp4", "A.mp4", "L.mp4", "I.mp4",
        "Express.mp4", "Arriving.mp4", "platform.mp4", "number.mp4", "1.mp4",
    ]
    assert seq.ready


@needs_videos
def test_number_prefers_dedicated_clip(tmp_path):
    """A 12553.mp4 must beat the digit split."""
    for name in ("attention", "train", "number", "12553"):
        (tmp_path / f"{name}.mp4").write_bytes(b"x")
    index = VideoIndex(tmp_path)
    index.build()
    resolved = Resolver(index, GlossMap(), Config()).resolve(
        ["attention", "train", "number", "12553"]
    )
    assert resolved[-1].status is Status.FOUND
    assert resolved[-1].strategy == "number:whole_number"
    assert resolved[-1].filenames == ["12553.mp4"]


@needs_videos
def test_digit_split_when_no_dedicated_clip():
    resolved = _generator().resolver.resolve(["12553"])[0]
    assert resolved.status is Status.FALLBACK
    assert resolved.filenames == ["1.mp4", "2.mp4", "5.mp4", "5.mp4", "3.mp4"]


@needs_videos
def test_character_fallback_spells_unknown_word():
    resolved = _generator().resolver.resolve(["vaishali"])[0]
    assert resolved.status is Status.FALLBACK
    assert resolved.strategy == "chars"
    assert len(resolved.clips) == len("vaishali")


def test_missing_token_never_raises(tmp_path):
    """No clips at all: the resolver reports, it does not crash."""
    (tmp_path / "train.mp4").write_bytes(b"x")
    index = VideoIndex(tmp_path)
    index.build()
    resolved = Resolver(index, GlossMap(), Config()).resolve(["train", "boarding", "77"])
    assert [t.status for t in resolved] == [Status.FOUND, Status.MISSING, Status.MISSING]
    assert resolved[1].clips == []


def test_partial_spelling_is_refused_by_default(tmp_path):
    """Missing one letter must not produce a half-spelled word."""
    for char in "cta":  # no "r": "cart" cannot be spelled
        (tmp_path / f"{char}.mp4").write_bytes(b"x")
    index = VideoIndex(tmp_path)
    index.build()
    strict = Resolver(index, GlossMap(), Config()).resolve(["cart"])[0]
    assert strict.status is Status.MISSING
    assert strict.clips == []

    lenient_cfg = Config()
    lenient_cfg.allow_partial_char_fallback = True
    lenient = Resolver(index, GlossMap(), lenient_cfg).resolve(["cart"])[0]
    assert lenient.status is Status.FALLBACK
    assert len(lenient.clips) == 3


@needs_videos
def test_phrase_clip_wins_over_single_words():
    resolved = _generator().resolver.resolve(["next", "station"])
    assert len(resolved) == 1
    assert resolved[0].strategy == "phrase"
    assert resolved[0].filenames == ["next_station.mp4"]


@needs_videos
def test_gloss_synonyms_and_stopwords():
    resolved = _generator().resolver.resolve(["pf", "is", "arrives"])
    assert resolved[0].filenames == ["platform.mp4"]
    assert resolved[1].clips == []  # stopword
    assert resolved[2].filenames == ["Arriving.mp4"]


# ------------------------------------------------------------------- sequence


@needs_videos
def test_validation_flags_a_vanished_file(tmp_path):
    gen = _generator()
    seq = gen.generate(DEMO)
    seq.clips.append(tmp_path / "does_not_exist.mp4")
    validate(seq)
    assert not seq.ready
    assert any("not found" in e for e in seq.validation_errors)


@needs_videos
def test_sequence_generation_is_fast():
    gen = _generator()
    gen.generate(DEMO)  # warm
    worst = max(gen.generate(DEMO).generation_ms for _ in range(20))
    assert worst < 20.0, f"generation took {worst:.2f} ms"


@needs_videos
def test_long_announcement_is_supported():
    text = " ".join([DEMO] * 12)
    seq = _generator().generate(text)
    assert seq.ready and seq.total == 21 * 12


# ------------------------------------------------------------------- playback


@needs_videos
def test_transitions_are_within_one_frame():
    """The seamlessness claim, asserted."""
    from slvs.player import SeamlessPlayer

    seq = _generator().generate(DEMO)
    stats = SeamlessPlayer(width=640, height=360, prefetch_frames=90).play(
        seq.clips, headless=True
    )
    assert stats.clips == len(seq.clips)
    assert stats.buffer_starvations == 0
    frame_ms = 1000 / 30
    # A boundary must cost no more than an ordinary frame plus scheduler slop.
    assert max(stats.transitions_ms) < frame_ms * 1.5


@needs_videos
def test_concat_preserves_every_frame():
    from slvs import concat
    from slvs.media import probe
    from slvs.player import SeamlessPlayer

    config = Config()
    seq = _generator().generate(DEMO)
    result = concat.render(seq.clips, config.build_dir)
    expected = sum(probe(p).frames for p in seq.clips)
    assert abs(probe(result.path).frames - expected) <= 1

    stats = SeamlessPlayer(width=640, height=360).play([result.path], headless=True)
    assert stats.transitions_ms == []  # one file: no boundaries left


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))
