#!/usr/bin/env python3
"""Operator console.

    python webapp.py            # then open http://127.0.0.1:8080

One text box, a microphone, and a Play button. Type or speak an announcement,
and the video runs. Tokenizing, lookup, number handling, character fallback, sequence
validation and concatenation all happen on the server; the page never sees
them unless something goes wrong, in which case it says so in one line.

Speech uses the browser's own recogniser when it can, and falls back to
server-side Vosk (offline) when it cannot. See slvs/speech.py.

Standard library only, no web framework, no CDN fonts. A station PC may be
offline and a kiosk should not fail because a font server is unreachable.

Playback uses the concat backend: the sequence is rendered to one MP4 and
handed to a single <video> element, which is the strongest possible guarantee
that nothing stutters between words.
"""

from __future__ import annotations

import argparse
import json
import mimetypes
import re
import threading
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from slvs import concat
from slvs.app import SequencerApp
from slvs.bridge import payload as build_payload
from slvs.config import CONFIG
from slvs.logging_setup import get_logger
from slvs.media import probe
from slvs.server import AnnouncementServer
from slvs import speech

log = get_logger("web")

APP: SequencerApp | None = None
SERVER: AnnouncementServer | None = None
BASE_URL: str | None = None
_LOCK = threading.Lock()

DEMO = "Attention train number 12553 Vaishali Express arriving platform number 1"

PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Announcement</title>
<style>
  :root {
    --paper: #faf9f6;
    --ink: #16181a;
    --muted: #6a6f75;
    --rule: #d8d5cc;
    --action: #24456f;
    --warn: #b07c00;
    --bad: #b4231c;
    --mono: ui-monospace, "SF Mono", "Cascadia Mono", Menlo, Consolas, monospace;
    --sans: system-ui, -apple-system, "Segoe UI", Roboto, sans-serif;
  }
  * { box-sizing: border-box; }
  html, body { height: 100%; }
  body {
    margin: 0; background: var(--paper); color: var(--ink);
    font-family: var(--sans); font-size: 15px;
    display: flex; flex-direction: column; align-items: center;
  }
  .wrap {
    width: 100%; max-width: 900px; padding: 22px 20px 30px;
    display: flex; flex-direction: column; gap: 16px; flex: 1; min-height: 0;
  }

  /* The video is the product; everything else is a caption. */
  .stage {
    flex: 1; min-height: 240px; background: #101214; border-radius: 4px;
    display: flex; align-items: center; justify-content: center;
    position: relative; overflow: hidden;
  }
  video {
    max-width: 100%; max-height: 100%; width: auto; height: auto;
    display: none; background: #101214;
  }
  video.on { display: block; }
  .idle {
    position: absolute; font-family: var(--mono); font-size: 13px;
    color: #6a7078; letter-spacing: .06em; text-align: center; padding: 0 20px;
  }
  .spin {
    position: absolute; width: 26px; height: 26px; border-radius: 50%;
    border: 2px solid #2c3238; border-top-color: #8a9199;
    animation: spin .7s linear infinite; display: none;
  }
  .spin.on { display: block; }
  @keyframes spin { to { transform: rotate(360deg); } }

  form { display: flex; gap: 10px; align-items: stretch; }
  .mic {
    flex: 0 0 auto; width: 48px; padding: 0; background: #fff;
    border: 1px solid var(--rule); color: var(--ink);
    display: flex; align-items: center; justify-content: center;
  }
  .mic svg { width: 19px; height: 19px; }
  .mic.live { background: var(--bad); border-color: var(--bad); color: #fff; }
  .mic.live svg { animation: pulse 1.1s ease-in-out infinite; }
  @keyframes pulse { 50% { opacity: .35; } }
  .mic.gone { display: none; }
  input.hearing { color: var(--muted); font-style: italic; }
  input[type=text] {
    flex: 1; min-width: 0; padding: 12px 14px;
    font-family: var(--mono); font-size: 15px; color: var(--ink);
    background: #fff; border: 1px solid var(--rule); border-radius: 3px;
  }
  input[type=text]:focus, button:focus-visible {
    outline: 2px solid var(--action); outline-offset: 2px;
  }
  button {
    font: inherit; font-weight: 600; padding: 12px 30px; border-radius: 3px;
    border: 1px solid var(--action); background: var(--action); color: #fff;
    cursor: pointer; flex: 0 0 auto;
  }
  button[disabled] { opacity: .45; cursor: not-allowed; }

  .status {
    font-family: var(--mono); font-size: 12px; color: var(--muted);
    min-height: 18px; line-height: 1.5;
  }
  .status.warn { color: var(--warn); }
  .status.bad { color: var(--bad); }
</style>
</head>
<body>
<div class="wrap">
  <div class="stage">
    <div class="idle" id="idle">Type an announcement and press Play</div>
    <div class="spin" id="spin"></div>
    <video id="video" controls playsinline></video>
  </div>

  <form id="form" autocomplete="off">
    <button type="button" class="mic" id="mic" title="Speak the announcement"
            aria-label="Speak the announcement">
      <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"
           stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
        <rect x="9" y="2" width="6" height="12" rx="3"></rect>
        <path d="M5 11a7 7 0 0 0 14 0"></path>
        <line x1="12" y1="18" x2="12" y2="22"></line>
      </svg>
    </button>
    <input type="text" id="text" value="__DEMO__" spellcheck="false"
           aria-label="Announcement">
    <button type="submit" id="play">Play</button>
  </form>

  <div class="status" id="status"></div>
</div>

<script>
const $ = (id) => document.getElementById(id);
const video = $("video");
// Optional, no visible control: /?grammar=1 turns on the ISL grammar pass.
const useGrammar = new URLSearchParams(location.search).get("grammar") === "1";

function say(text, kind) {
  $("status").textContent = text;
  $("status").className = "status" + (kind ? " " + kind : "");
}

function busy(on) {
  $("play").disabled = on;
  $("spin").classList.toggle("on", on);
  if (on) $("idle").style.display = "none";
}

$("form").onsubmit = async (e) => {
  e.preventDefault();
  const text = $("text").value.trim();
  if (!text) { say("Type an announcement first."); return; }

  busy(true);
  say("preparing\\u2026");
  try {
    const res = await fetch("/api/play", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ text, grammar: useGrammar }),
    });
    const data = await res.json();
    if (!res.ok) throw new Error(data.error || "could not prepare the announcement");

    video.src = data.url;
    video.classList.add("on");
    $("idle").style.display = "none";

    try {
      await video.play();
    } catch {
      say("Ready \\u2014 press play on the video.", "warn");
      busy(false);
      return;
    }

    let line = `${data.clips} clips \\u00b7 ${data.duration.toFixed(1)}s`;
    if (data.gloss) line += ` \\u00b7 ${data.gloss}`;
    if (data.missing && data.missing.length) {
      say(`${line}\\nNo video for: ${data.missing.join(", ")} \\u2014 skipped.`, "warn");
    } else {
      say(line);
    }
  } catch (err) {
    say(err.message, "bad");
    $("idle").style.display = video.classList.contains("on") ? "none" : "block";
  } finally {
    busy(false);
  }
};

// ---------------------------------------------------------------- speech
//
// Two recognisers. The browser's own is instant and needs nothing installed,
// but it is Chrome/Edge only and ships the audio to Google, so it dies with
// the network. Vosk on the server is offline and accent-tunable. Prefer the
// first, fall back to the second, and say which one is running so a wrong
// transcript can be traced to the right place.

const LANG = new URLSearchParams(location.search).get("lang") || "en-IN";
const SpeechRec = window.SpeechRecognition || window.webkitSpeechRecognition;
let recogniser = null;
let recorder = null;
let listening = false;

function micState(on) {
  listening = on;
  $("mic").classList.toggle("live", on);
  $("mic").title = on ? "Stop listening" : "Speak the announcement";
  if (!on) $("text").classList.remove("hearing");
}

function heard(text, final) {
  $("text").value = text;
  $("text").classList.toggle("hearing", !final);
}

/* An announcement is only useful if it is right. ASR mishears digits more than
   anything else, and "platform four" arriving as "platform for" would send a
   deaf passenger to the wrong place, so what was recognised is always shown
   before it plays rather than after. */
function playHeard(text, engine) {
  heard(text, true);
  say(`heard (${engine}): \u201c${text}\u201d`);
  $("form").requestSubmit();
}

function startBrowserSpeech() {
  recogniser = new SpeechRec();
  recogniser.lang = LANG;
  recogniser.interimResults = true;
  recogniser.continuous = false;
  recogniser.maxAlternatives = 1;

  let finalText = "";
  recogniser.onstart = () => { micState(true); say("listening\u2026"); $("text").value = ""; };
  recogniser.onresult = (event) => {
    let interim = "";
    for (let i = event.resultIndex; i < event.results.length; i++) {
      const chunk = event.results[i][0].transcript;
      if (event.results[i].isFinal) finalText += chunk;
      else interim += chunk;
    }
    heard((finalText + interim).trim(), false);
  };
  recogniser.onerror = (event) => {
    micState(false);
    if (event.error === "not-allowed" || event.error === "service-not-allowed") {
      say("Microphone blocked. Allow it in the browser, or use http://localhost.", "bad");
    } else if (event.error === "network") {
      say("Browser speech needs internet. Falling back to offline recognition.", "warn");
      useServerSpeech = true;
    } else if (event.error !== "aborted" && event.error !== "no-speech") {
      say(`speech error: ${event.error}`, "bad");
    } else if (event.error === "no-speech") {
      say("Heard nothing.", "warn");
    }
  };
  recogniser.onend = () => {
    micState(false);
    const text = finalText.trim();
    if (text) playHeard(text, "browser");
  };
  recogniser.start();
}

async function startServerSpeech() {
  let stream;
  try {
    stream = await navigator.mediaDevices.getUserMedia({ audio: true });
  } catch (err) {
    say(
      location.protocol === "https:" || location.hostname === "localhost"
        ? "Microphone blocked. Allow it in the browser."
        : "The microphone needs https or localhost. Open this page on the station PC itself.",
      "bad",
    );
    return;
  }

  const chunks = [];
  recorder = new MediaRecorder(stream);
  recorder.ondataavailable = (e) => { if (e.data.size) chunks.push(e.data); };
  recorder.onstop = async () => {
    stream.getTracks().forEach((t) => t.stop());
    micState(false);
    if (!chunks.length) { say("Heard nothing.", "warn"); return; }
    say("transcribing\u2026");
    try {
      const res = await fetch("/api/transcribe", {
        method: "POST",
        headers: { "Content-Type": chunks[0].type || "audio/webm" },
        body: new Blob(chunks),
      });
      const data = await res.json();
      if (!res.ok) throw new Error(data.error || "transcription failed");
      if (!data.text) { say("Heard nothing.", "warn"); return; }
      playHeard(data.text, data.engine);
    } catch (err) {
      say(err.message, "bad");
    }
  };
  recorder.start();
  micState(true);
  say("listening\u2026 press the microphone again to stop");
}

let useServerSpeech = !SpeechRec;

$("mic").onclick = async () => {
  if (listening) {
    if (recogniser) recogniser.stop();
    if (recorder && recorder.state === "recording") recorder.stop();
    return;
  }
  if (useServerSpeech) await startServerSpeech();
  else startBrowserSpeech();
};

// Hide the microphone entirely if neither path can work here.
if (!SpeechRec && !(navigator.mediaDevices && window.MediaRecorder)) {
  $("mic").classList.add("gone");
} else if (useServerSpeech) {
  fetch("/api/speech").then((r) => r.json()).then((info) => {
    if (!info.available) {
      $("mic").classList.add("gone");
      console.info("server speech unavailable:", info.reason);
    }
  }).catch(() => $("mic").classList.add("gone"));
}

// After one announcement, select the text so the next can be typed straight over it.
video.addEventListener("ended", () => $("text").select());
$("text").focus();
$("text").select();
</script>
</body>
</html>"""


class Handler(BaseHTTPRequestHandler):
    server_version = "slvs/0.5"

    def log_message(self, fmt: str, *args) -> None:  # quieter default logging
        log.debug("%s - %s", self.address_string(), fmt % args)

    # ------------------------------------------------------------ helpers

    def _json(self, payload: dict, status: int = 200) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_json(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        if not length:
            return {}
        return json.loads(self.rfile.read(length) or b"{}")

    # ---------------------------------------------------------------- GET

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        if parsed.path in ("/", "/index.html"):
            body = PAGE.replace("__DEMO__", DEMO).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif parsed.path == "/api/status":
            assert APP is not None
            self._json({"entries": len(APP.index), "video_dir": str(APP.config.video_dir)})
        elif parsed.path == "/api/displays":
            if SERVER is None:
                self._json({"enabled": False, "displays": [], "queue_depth": 0})
            else:
                self._json({
                    "enabled": True,
                    "port": SERVER.port,
                    "displays": SERVER.displays(),
                    "queue_depth": SERVER.queue_depth,
                })
        elif parsed.path == "/api/speech":
            usable, reason = speech.available()
            self._json({"available": usable, "reason": reason})
        elif parsed.path == "/media":
            self._serve_media(parse_qs(parsed.query).get("f", [""])[0])
        else:
            self._json({"error": "not found"}, 404)

    def _serve_media(self, name: str) -> None:
        assert APP is not None
        # Only files this process rendered may be served.
        if not re.fullmatch(r"seq_[0-9a-f]{16}\.mp4", name or ""):
            self._json({"error": "bad media reference"}, 400)
            return
        path = APP.config.build_dir / name
        if not path.is_file():
            self._json({"error": "not rendered"}, 404)
            return

        size = path.stat().st_size
        ctype = mimetypes.guess_type(str(path))[0] or "video/mp4"
        rng = self.headers.get("Range")
        start, end = 0, size - 1
        status = 200
        if rng:
            match = re.fullmatch(r"bytes=(\d*)-(\d*)", rng.strip())
            if match:
                if match.group(1):
                    start = int(match.group(1))
                    if match.group(2):
                        end = min(int(match.group(2)), size - 1)
                elif match.group(2):  # suffix range
                    start = max(0, size - int(match.group(2)))
                status = 206

        length = max(0, end - start + 1)
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(length))
        if status == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.end_headers()
        try:
            with path.open("rb") as fh:
                fh.seek(start)
                remaining = length
                while remaining > 0:
                    chunk = fh.read(min(262144, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)
        except (BrokenPipeError, ConnectionResetError):
            # The browser abandons a range request on every seek. Normal.
            log.debug("client closed during media transfer")

    # --------------------------------------------------------------- POST

    def do_POST(self) -> None:
        assert APP is not None
        route = urlparse(self.path).path
        try:
            if route == "/api/transcribe":
                self._json(self._transcribe())
                return
            payload = self._read_json()
            if route == "/api/play":
                self._json(self._play(payload))
            elif route == "/api/sequence":
                self._json(self._sequence(payload))
            elif route == "/api/send":
                self._json(self._send(payload))
            elif route == "/api/reindex":
                with _LOCK:
                    APP.reindex()
                self._json({"entries": len(APP.index), "video_dir": str(APP.config.video_dir)})
            else:
                self._json({"error": "not found"}, 404)
        except ValueError as exc:
            # Expected, explainable problems: say what happened, no stack trace.
            self._json({"error": str(exc)}, 400)
        except Exception as exc:
            log.error("request failed: %s\n%s", exc, traceback.format_exc())
            self._json({"error": f"{type(exc).__name__}: {exc}"}, 500)

    # ------------------------------------------------------------ actions

    def _play(self, payload: dict) -> dict:
        """The one call the page makes: text in, playable URL out.

        Everything the old two-step flow exposed — tokens, strategies, per-clip
        status — still happens, it just is not the operator's problem. The only
        thing that surfaces is a word with no video, because that is the one
        outcome a person watching the screen would otherwise not understand.
        """
        assert APP is not None
        text = (payload.get("text") or "").strip()
        if not text:
            raise ValueError("empty announcement")

        with _LOCK:
            seq = APP.build_sequence(text, use_grammar=bool(payload.get("grammar")))
            if not seq.clips:
                missing = ", ".join(t.token for t in seq.missing_tokens)
                raise ValueError(
                    f"No video for any word in that announcement: {missing}"
                    if missing else "Nothing to play."
                )
            result = concat.render(seq.clips, APP.config.build_dir)
            concat.prune_cache(APP.config.build_dir)

        info = probe(result.path)
        log.info(
            "play %s: %d clips, %.1fs, %s",
            seq.announcement_id, seq.total, info.duration,
            "cached" if result.cached else f"{result.elapsed_ms:.0f} ms {result.method}",
        )
        return {
            "url": f"/media?f={result.path.name}",
            "announcement_id": seq.announcement_id,
            "clips": seq.total,
            "duration": round(info.duration, 2) if info.ok else 0.0,
            "missing": [t.token for t in seq.missing_tokens],
            "gloss": (
                " ".join(g.upper() for g in seq.grammar.glosses) if seq.grammar else None
            ),
            "cached": result.cached,
            "render_ms": round(result.elapsed_ms, 1),
        }

    def _transcribe(self) -> dict:
        """Audio in, text out. The page posts here only when the browser's own
        recogniser is unavailable or has failed."""
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            raise ValueError("no audio received")
        if length > speech.MAX_AUDIO_BYTES:
            raise ValueError("audio too large")
        result = speech.transcribe(self.rfile.read(length))
        if not result.ok:
            raise ValueError(result.error)
        return {"text": result.text, "engine": result.engine}

    def _sequence(self, payload: dict) -> dict:
        """Full resolution detail. The page no longer uses this; kept for
        debugging and for anything scripted against the console."""
        assert APP is not None
        text = (payload.get("text") or "").strip()
        if not text:
            raise ValueError("empty announcement")
        with _LOCK:
            seq = APP.build_sequence(text, use_grammar=bool(payload.get("grammar")))
        data = seq.to_dict()
        fallback_paths = {str(p) for t in seq.fallback_tokens for p in t.clips}
        data["clips"] = [
            {"name": p.name, "fallback": str(p) in fallback_paths} for p in seq.clips
        ]
        return data

    def _send(self, payload: dict) -> dict:
        """Push to connected Unreal displays instead of the browser."""
        assert APP is not None
        if SERVER is None:
            raise ValueError("display server not running (start with --display-port)")
        text = (payload.get("text") or "").strip()
        with _LOCK:
            seq = APP.build_sequence(text, use_grammar=bool(payload.get("grammar")))
            if not seq.clips:
                raise ValueError("nothing to send")
            rendered = concat.render(seq.clips, APP.config.build_dir).path
        report = SERVER.send(build_payload(seq, rendered, BASE_URL))
        report["announcement_id"] = seq.announcement_id
        return report


def main() -> int:
    global APP, SERVER, BASE_URL
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8080)
    ap.add_argument("--videos", type=Path)
    ap.add_argument(
        "--display-port", type=int,
        help="also run the Unreal display server on this port",
    )
    ap.add_argument("--base-url", help="e.g. http://10.0.0.5:8080, for remote displays")
    args = ap.parse_args()

    if args.videos:
        CONFIG.video_dir = args.videos
    APP = SequencerApp(CONFIG)
    BASE_URL = args.base_url

    if args.display_port:
        SERVER = AnnouncementServer("0.0.0.0", args.display_port, name="slvs-console")
        SERVER.start()
        print(f"display server on 0.0.0.0:{args.display_port}")

    server = ThreadingHTTPServer((args.host, args.port), Handler)
    print(f"operator console on http://{args.host}:{args.port}  ({len(APP.index)} clips indexed)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nshutting down")
    finally:
        server.server_close()
        if SERVER:
            SERVER.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
