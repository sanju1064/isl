"""Offline speech recognition.

Two paths get audio into this system, and they exist for different reasons:

  1. The browser's Web Speech API. Zero install, works immediately, and is what
     the page uses when it can. But Chrome sends the audio to Google's servers,
     so it needs a working internet connection, and it is Chrome/Edge only.

  2. This module. Vosk runs entirely on the machine — no network, no per-request
     cost, and no dependency on a third party staying up. A railway station PC
     is exactly the case that path 1 fails: intermittent connectivity, and an
     announcement system that stops working when the link drops is not an
     announcement system.

The page falls back to this automatically when Web Speech is unavailable.

Vosk is optional. If it is not installed the endpoint reports that clearly and
typed input carries on working; nothing else in the system depends on it.

    pip install vosk

Then fetch a model and point SLVS_VOSK_MODEL at it. For Indian-accented English
use the Indian model rather than the generic one — the difference on station
vocabulary and on digits is not subtle:

    vosk-model-small-en-in-0.4     ~40 MB, Indian English
    vosk-model-small-hi-0.22       ~40 MB, Hindi

from https://alphacephei.com/vosk/models
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

from .logging_setup import get_logger

log = get_logger("speech")

SAMPLE_RATE = 16000
MAX_AUDIO_BYTES = 10_000_000  # ~5 minutes of webm/opus; a sane upload ceiling

_MODEL = None
_MODEL_PATH: Path | None = None


@dataclass
class Transcript:
    text: str
    engine: str
    ok: bool = True
    error: str = ""


def model_path() -> Path | None:
    """Where the Vosk model lives, if one is configured and present."""
    env = os.environ.get("SLVS_VOSK_MODEL")
    candidates = [Path(env)] if env else []
    candidates += sorted(Path("models").glob("vosk-model*")) if Path("models").is_dir() else []
    for candidate in candidates:
        if candidate.is_dir():
            return candidate
    return None


def available() -> tuple[bool, str]:
    """Return (usable, reason). Never raises, never imports vosk on failure."""
    if shutil.which("ffmpeg") is None:
        return False, "ffmpeg is not installed"
    try:
        import vosk  # noqa: F401
    except ImportError:
        return False, "vosk is not installed (pip install vosk)"
    path = model_path()
    if path is None:
        return False, "no Vosk model found (set SLVS_VOSK_MODEL, or put one in models/)"
    return True, str(path)


def _load_model():
    """Load once and keep it. Loading is seconds; recognising is milliseconds."""
    global _MODEL, _MODEL_PATH
    path = model_path()
    if path is None:
        raise RuntimeError("no Vosk model configured")
    if _MODEL is None or _MODEL_PATH != path:
        import vosk

        vosk.SetLogLevel(-1)  # the default chatter is not useful in our logs
        log.info("loading Vosk model from %s", path)
        _MODEL = vosk.Model(str(path))
        _MODEL_PATH = path
    return _MODEL


def to_pcm(audio: bytes) -> bytes:
    """Decode whatever the browser recorded into 16 kHz mono signed 16-bit PCM.

    MediaRecorder emits webm/opus on Chrome and ogg/opus on Firefox, and neither
    is something a recogniser reads directly. ffmpeg is already a dependency, so
    it does the conversion rather than adding an audio library.
    """
    if not audio:
        raise ValueError("no audio received")
    if len(audio) > MAX_AUDIO_BYTES:
        raise ValueError("audio too large")

    result = subprocess.run(
        [
            "ffmpeg", "-v", "error",
            "-i", "pipe:0",
            "-ar", str(SAMPLE_RATE), "-ac", "1",
            "-f", "s16le", "pipe:1",
        ],
        input=audio, capture_output=True, timeout=60,
    )
    if result.returncode != 0 or not result.stdout:
        # ffmpeg's stderr is for the log, not for someone standing at a console.
        log.warning("audio decode failed: %s", result.stderr.decode(errors="replace")[:300])
        raise ValueError("Could not read that recording.")
    if len(result.stdout) < SAMPLE_RATE:  # under ~0.5 s of audio
        raise ValueError("Recording too short.")
    return result.stdout


def transcribe(audio: bytes) -> Transcript:
    """Audio bytes in, text out. Reports failure rather than raising."""
    usable, reason = available()
    if not usable:
        return Transcript("", "vosk", ok=False, error=reason)

    try:
        pcm = to_pcm(audio)
    except (ValueError, subprocess.TimeoutExpired) as exc:
        return Transcript("", "vosk", ok=False, error=str(exc))

    try:
        import vosk

        recogniser = vosk.KaldiRecognizer(_load_model(), SAMPLE_RATE)
        recogniser.SetWords(False)
        # Feed in chunks; AcceptWaveform on a very large buffer is wasteful.
        step = SAMPLE_RATE * 2 * 2  # two seconds of 16-bit mono
        for offset in range(0, len(pcm), step):
            recogniser.AcceptWaveform(pcm[offset : offset + step])
        text = json.loads(recogniser.FinalResult()).get("text", "").strip()
    except Exception as exc:  # a recogniser fault must not take the console down
        log.exception("vosk transcription failed")
        return Transcript("", "vosk", ok=False, error=f"{type(exc).__name__}: {exc}")

    seconds = len(pcm) / (SAMPLE_RATE * 2)
    log.info("transcribed %.1fs of audio -> %r", seconds, text)
    return Transcript(text, "vosk", ok=True)
