"""Clip inspection, validation, and normalization.

Mismatched clips are the root cause of most "it hitches between words" bugs:
a decoder that has to reconfigure for a new resolution or frame rate costs
frames, and a concat with stream copy simply refuses to run. This module tells
you which clips deviate from the house profile and can rewrite them.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from dataclasses import dataclass, field
from fractions import Fraction
from pathlib import Path

from .config import MediaProfile
from .logging_setup import get_logger

log = get_logger("media")


def ffmpeg_available() -> bool:
    return shutil.which("ffmpeg") is not None and shutil.which("ffprobe") is not None


@dataclass
class ClipInfo:
    path: Path
    width: int = 0
    height: int = 0
    fps: float = 0.0
    duration: float = 0.0
    frames: int = 0
    video_codec: str = ""
    pixel_format: str = ""
    audio_codec: str = ""
    audio_sample_rate: int = 0
    has_audio: bool = False
    error: str = ""

    @property
    def ok(self) -> bool:
        return not self.error

    def to_dict(self) -> dict:
        d = self.__dict__.copy()
        d["path"] = str(self.path)
        return d


@dataclass
class ValidationReport:
    profile: MediaProfile
    clips: list[ClipInfo] = field(default_factory=list)
    issues: dict[str, list[str]] = field(default_factory=dict)

    @property
    def conforming(self) -> list[ClipInfo]:
        return [c for c in self.clips if c.ok and str(c.path) not in self.issues]

    @property
    def deviating(self) -> list[ClipInfo]:
        return [c for c in self.clips if str(c.path) in self.issues]

    @property
    def unreadable(self) -> list[ClipInfo]:
        return [c for c in self.clips if not c.ok]

    @property
    def concat_safe(self) -> bool:
        """True when every clip shares a codec/geometry, so -c copy will work."""
        readable = [c for c in self.clips if c.ok]
        if not readable:
            return False
        first = readable[0]
        return all(
            (c.width, c.height, c.video_codec, c.pixel_format, round(c.fps, 3))
            == (first.width, first.height, first.video_codec, first.pixel_format, round(first.fps, 3))
            and c.has_audio == first.has_audio
            for c in readable
        )

    def text_report(self) -> str:
        lines = ["MEDIA VALIDATION REPORT", f"  standard: {self.profile.as_dict()}", ""]
        lines.append(f"  {len(self.clips)} clip(s) inspected")
        lines.append(f"  {len(self.conforming)} conform")
        lines.append(f"  {len(self.deviating)} deviate")
        lines.append(f"  {len(self.unreadable)} unreadable")
        lines.append(
            f"  stream-copy concat: {'SAFE' if self.concat_safe else 'NOT SAFE (re-encode needed)'}"
        )
        if self.deviating:
            lines += ["", "  Deviations:"]
            for clip in self.deviating:
                lines.append(f"    {clip.path.name}")
                for issue in self.issues[str(clip.path)]:
                    lines.append(f"      - {issue}")
        if self.unreadable:
            lines += ["", "  Unreadable:"]
            for clip in self.unreadable:
                lines.append(f"    {clip.path.name}: {clip.error}")
        return "\n".join(lines)


def probe(path: Path) -> ClipInfo:
    """Read stream properties with ffprobe. Never raises."""
    info = ClipInfo(path=Path(path))
    if not ffmpeg_available():
        info.error = "ffprobe not installed"
        return info
    try:
        raw = subprocess.run(
            [
                "ffprobe", "-v", "error", "-print_format", "json",
                "-show_streams", "-show_format", str(path),
            ],
            capture_output=True, text=True, timeout=30, check=True,
        ).stdout
        data = json.loads(raw)
    except subprocess.CalledProcessError as exc:
        info.error = (exc.stderr or "ffprobe failed").strip()[:200]
        return info
    except Exception as exc:  # timeout, bad json, unreadable file
        info.error = f"{type(exc).__name__}: {exc}"[:200]
        return info

    for stream in data.get("streams", []):
        if stream.get("codec_type") == "video" and not info.video_codec:
            info.video_codec = stream.get("codec_name", "")
            info.width = int(stream.get("width") or 0)
            info.height = int(stream.get("height") or 0)
            info.pixel_format = stream.get("pix_fmt", "")
            rate = stream.get("avg_frame_rate") or stream.get("r_frame_rate") or "0/1"
            try:
                info.fps = float(Fraction(rate)) if not rate.endswith("/0") else 0.0
            except (ZeroDivisionError, ValueError):
                info.fps = 0.0
            info.frames = int(stream.get("nb_frames") or 0)
        elif stream.get("codec_type") == "audio" and not info.audio_codec:
            info.has_audio = True
            info.audio_codec = stream.get("codec_name", "")
            info.audio_sample_rate = int(stream.get("sample_rate") or 0)

    info.duration = float(data.get("format", {}).get("duration") or 0.0)
    if info.frames == 0 and info.fps and info.duration:
        info.frames = round(info.duration * info.fps)
    if not info.video_codec:
        info.error = "no video stream"
    return info


def validate_clips(paths: list[Path], profile: MediaProfile) -> ValidationReport:
    report = ValidationReport(profile=profile)
    for path in paths:
        info = probe(path)
        report.clips.append(info)
        if not info.ok:
            continue
        issues: list[str] = []
        if (info.width, info.height) != (profile.width, profile.height):
            issues.append(f"resolution {info.width}x{info.height} != {profile.width}x{profile.height}")
        if abs(info.fps - profile.fps) > 0.01:
            issues.append(f"fps {info.fps:.3f} != {profile.fps}")
        if info.video_codec != profile.video_codec:
            issues.append(f"video codec {info.video_codec} != {profile.video_codec}")
        if info.pixel_format != profile.pixel_format:
            issues.append(f"pixel format {info.pixel_format} != {profile.pixel_format}")
        if profile.require_audio:
            if not info.has_audio:
                issues.append("no audio stream")
            else:
                if info.audio_codec != profile.audio_codec:
                    issues.append(f"audio codec {info.audio_codec} != {profile.audio_codec}")
                if info.audio_sample_rate != profile.audio_sample_rate:
                    issues.append(
                        f"sample rate {info.audio_sample_rate} != {profile.audio_sample_rate}"
                    )
        if issues:
            report.issues[str(info.path)] = issues
    log.info(
        "validated %d clip(s): %d conform, %d deviate, %d unreadable",
        len(report.clips), len(report.conforming), len(report.deviating), len(report.unreadable),
    )
    return report


def normalize_clip(src: Path, dst: Path, profile: MediaProfile) -> bool:
    """Rewrite one clip to the house profile. Returns True on success."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        "ffmpeg", "-y", "-v", "error", "-i", str(src),
        "-vf", (
            f"scale={profile.width}:{profile.height}:force_original_aspect_ratio=decrease,"
            f"pad={profile.width}:{profile.height}:(ow-iw)/2:(oh-ih)/2:color=black,"
            f"fps={profile.fps}"
        ),
        "-c:v", "libx264", "-preset", "medium", "-crf", "20",
        "-pix_fmt", profile.pixel_format,
        # Keyframe every frame boundary group keeps concat joins clean.
        "-g", str(int(profile.fps)), "-keyint_min", str(int(profile.fps)),
        "-movflags", "+faststart",
    ]
    if profile.require_audio:
        cmd += ["-c:a", "aac", "-ar", str(profile.audio_sample_rate), "-ac", "2"]
    else:
        cmd += ["-an"]
    cmd.append(str(dst))

    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        log.error("normalize failed for %s: %s", src.name, result.stderr.strip()[:200])
        return False
    log.info("normalized %s -> %s", src.name, dst)
    return True
