"""Central configuration for the sign/gloss video sequencer.

Everything that a deployment might want to change lives here so that no other
module has to hard-code a path or a codec name.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent

VIDEO_EXTENSIONS = (".mp4", ".mov", ".mkv", ".webm", ".avi")


@dataclass
class MediaProfile:
    """The house standard every clip should conform to.

    Clips that deviate are still playable, but they are the usual cause of a
    visible hitch at a clip boundary, so `slvs.media` reports them.
    """

    width: int = 1920
    height: int = 1080
    fps: float = 30.0
    video_codec: str = "h264"
    pixel_format: str = "yuv420p"
    audio_codec: str = "aac"
    audio_sample_rate: int = 48000
    require_audio: bool = False

    def as_dict(self) -> dict:
        return {
            "resolution": f"{self.width}x{self.height}",
            "fps": self.fps,
            "video_codec": self.video_codec,
            "pixel_format": self.pixel_format,
            "audio_codec": self.audio_codec,
            "audio_sample_rate": self.audio_sample_rate,
        }


@dataclass
class Config:
    video_dir: Path = PROJECT_ROOT / "videos"
    data_dir: Path = PROJECT_ROOT / "data"
    build_dir: Path = PROJECT_ROOT / "build"
    log_dir: Path = PROJECT_ROOT / "logs"

    index_cache: Path = PROJECT_ROOT / "data" / "video_index.json"
    gloss_map: Path = PROJECT_ROOT / "data" / "gloss_map.json"
    grammar_rules: Path = PROJECT_ROOT / "data" / "isl_grammar.json"

    # The ISL grammar pass reorders the clause. It is off by default because
    # its rules are unvalidated (see slvs/grammar.py); literal English order is
    # the safe fallback and matches the original specification exactly.
    grammar_enabled: bool = False

    profile: MediaProfile = field(default_factory=MediaProfile)

    # Longest multi-word phrase the resolver will try to match as a single clip.
    max_phrase_words: int = 3

    # Playback
    display_width: int = 1280
    display_height: int = 720
    # Frames held ahead of the display loop. 90 frames at 30 fps = 3 s of runway,
    # which is far more than the worst-case cost of opening the next file.
    prefetch_frames: int = 90

    # If a word falls back to letters and one letter is missing, spelling it
    # partially would sign a different word. Off by default: report it instead.
    allow_partial_char_fallback: bool = False

    def ensure_dirs(self) -> None:
        for d in (self.video_dir, self.data_dir, self.build_dir, self.log_dir):
            d.mkdir(parents=True, exist_ok=True)


CONFIG = Config()
