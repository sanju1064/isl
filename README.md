# Sign / Gloss Video Sequencer

Turns a railway announcement into an ordered list of sign-language clips and
plays them as one continuous video.

```
Attention train number 12553 Vaishali Express arriving platform number 1
  -> attention  train  number  1 2 5 5 3  V A I S H A L I  Express Arriving platform number 1
  -> 21 clips, 14.7 s, played with no visible seam
```

Measured on the sample library: sequence generation **0.28 ms**, worst clip
transition **33.3 ms** — exactly one frame at 30 fps, i.e. no extra delay at a
boundary at all.

---

## Install

```bash
python -m venv .venv && source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -r requirements.txt
```

ffmpeg and ffprobe must be on `PATH`:

| Platform | Command |
|---|---|
| Ubuntu/Debian | `sudo apt install ffmpeg` |
| macOS | `brew install ffmpeg` |
| Windows | `winget install Gyan.FFmpeg` |

Generate the sample clip library (placeholder colour cards, so the pipeline can
be exercised before real footage exists):

```bash
python tools/make_sample_videos.py --out videos
```

Then drop real clips into `videos/`. Filenames are the vocabulary; capitalisation
does not matter.

---

## Run

```bash
# Operator console (browser)
python webapp.py                       # http://127.0.0.1:8080

# Resolve a sentence and print the plan
python cli.py sequence "Attention train number 12553 Vaishali Express arriving platform number 1"

# ISL grammar pass (off by default)
python cli.py sequence "..." --grammar
python cli.py explain  "..."      # every transformation, with confidence
python cli.py compare  "..."      # literal order beside ISL order

# Play it
python cli.py play "..." --fullscreen              # frame-pipeline player
python cli.py play "..." --backend concat          # render to one file, then play
python cli.py play "..." --headless                # no window, timings only

# Check clips against the media profile, and optionally rewrite them
python cli.py validate
python cli.py validate --normalize

# Latency measurements
python cli.py bench --runs 20 --json-out data/perf_report.json

# Display server for Unreal clients
python cli.py serve --port 9099
python tools/mock_display.py --name PF1 --realtime   # stand-in for Unreal

# Operator console with the display server attached
python webapp.py --display-port 9099 --base-url http://10.0.0.5:8080

# One-shot payload on disk
python cli.py export "..." --render --out data/payloads

# Tests
python -m pytest tests -q
```

---

## Architecture

```
sentence
   |
   v
normalize -> tokenize            slvs/tokenizer.py
   |
   v
gloss map + lookup priority      slvs/resolver.py
   |    |            \
   |    |             +-- number rules      slvs/numbers.py
   |    |             +-- char fallback     slvs/fallback.py
   |    v
   |  video index (built once)   slvs/index.py
   v
sequence generator + validator   slvs/sequence.py
   |
   +--> seamless player          slvs/player.py     (display now)
   +--> concat renderer          slvs/concat.py     (one file)
   +--> Unreal bridge            slvs/bridge.py     (JSON out)
```

| Module | Job |
|---|---|
| `config.py` | Paths and the house media profile (1920×1080, 30 fps, H.264, AAC 48 kHz). |
| `logging_setup.py` | Console + rotating file log, sized for unattended running. |
| `tokenizer.py` | Unicode fold, punctuation strip, lowercase; splits `PF-3` into `pf`,`3`. |
| `index.py` | Scans `videos/` once at startup into a dict. Lookup is a dict hit. |
| `numbers.py` | Ordered rule registry. Whole-number clip first, then digit split. |
| `fallback.py` | Fingerspelling, with a guard against half-spelled words. |
| `grammar.py` | ISL clause reordering. Off by default; see below. |
| `resolver.py` | The priority chain and the English→gloss synonym layer. |
| `sequence.py` | Builds and validates the sequence object; formats the preview. |
| `media.py` | ffprobe inspection, conformance report, normalization. |
| `concat.py` | Renders a sequence to one MP4, cached by content hash. |
| `player.py` | The seamless player. |
| `protocol.py` | Wire format: newline-delimited JSON, with reassembly. |
| `server.py` | Display registry, announcement queue, heartbeat, catch-up. |
| `bridge.py` | Payload builder, plus a one-shot sender for scripted use. |
| `app.py` | Holds the index and resolver open across announcements. |

### Lookup priority

1. **Phrase clip** — `next_station.mp4` matched from `next station`, longest window first
2. **Word clip** — `attention.mp4`
3. **Gloss rewrite** — stopwords dropped, `pf` → `platform`, `arrives` → `arriving`
4. **Number rules** — `12553.mp4` if it exists, else `1 2 5 5 3`
5. **Character fallback** — `vaishali` → `V A I S H A L I`
6. **MISSING** — reported in the interface, playback continues

Digit tokens enter at step 4 rather than step 2. The outcome is identical
(a dedicated `12553.mp4` still wins, because that is the number module's own
first rule), but it means a future rule — "read coach numbers digit by digit
even when a whole clip exists" — can be added to `numbers.py` and actually take
effect, instead of being silently shadowed by the generic word lookup.

---

## The ISL grammar pass

Signing English word order with ISL vocabulary produces something a deaf
passenger can decode with effort but does not read naturally — roughly the
experience of reading Hindi words arranged in English syntax. `grammar.py`
reorders the clause:

```
English : Attention train number 12553 Vaishali Express arriving platform number 1
ISL     : ATTENTION TRAIN 12553 VAISHALI EXPRESS PLATFORM 1 ARRIVE
```

What changed: the verb moved to the end (ISL is verb-final), the locative moved
in front of it, the noun "number" is not separately signed, and "arriving"
became the uninflected citation form. Other implemented rules: no copula, no
articles, most prepositions unsigned, negation after the predicate, wh-words
clause-final, time expressions fronted.

**These rules are unvalidated.** They are drawn from published descriptions of
Indo-Pakistani Sign Language word order. No deaf ISL user has reviewed them, and
the railway announcement register is not something the literature covers. A
system that confidently signs wrong grammar at a station is worse than one that
signs obviously literal glosses, because nobody notices it is wrong.

So the pass is **off by default**, and the review path is built in:

```
$ python cli.py explain "Train 12553 running late by 30 minutes"

English : train 12553 running late by 30 minutes
ISL     : TRAIN 12553 LATE 30 MINUTE

CHUNKS (in ISL order)
  AGENT      TRAIN 12553      from train 12553          [train_identifier]
  ACTION     LATE 30 MINUTE   from running late 30 minutes  [predicate]

TRANSFORMATIONS
  [high  ] pretag        '30 minutes' read as a duration
  [high  ] predicate     'running late' is one predicate -> LATE
  [high  ] duration      '30 minutes' kept with the predicate, not fronted
  [high  ] unsigned      dropped 'by': not signed in ISL
```

Every rule carries a confidence. Vocabulary, the unsigned-word list, category
assignments, and predicate collocations all live in `data/isl_grammar.json`, so
a consultant can change behaviour and re-run `explain` without touching Python.

### Digits are the dangerous part

`12553` is a train, `5 30` is a clock time, and `30` (minutes) is a duration.
After tokenization they are indistinguishable, so the surrounding words decide —
including the prepositions that carry no sign themselves, which is why the
pre-tagging pass runs *before* they are dropped:

```
"arriving platform 4 at 5 30"    -> 5 30 ... PLATFORM 4 ARRIVE   (clock, fronted)
"running late by 30 minutes"     -> ... LATE 30 MINUTE           (duration, stays)
```

Reordering can also push two unrelated numbers together, and a viewer cannot see
chunk boundaries. That case is detected and reported rather than signed:

```
[low] digit_adjacency  AMBIGUOUS: TIME ends in 30 and AGENT starts with 12553;
                       they will read as one number
```

---

## Why playback is built this way

The brief sketches two players swapped back and forth. That was not used, for a
reason worth stating plainly: **swapping players does not remove the seam, it
moves it into the window compositor**, where it appears as a flicker on some
machines and not others, and behaves differently under a different GPU driver or
window manager. That is the worst possible failure mode for an unattended public
display — it passes every test on the development machine.

So the seam is removed instead of hidden. Two backends, both seamless by
construction:

**1. Frame pipeline** (`player.py`, default) — one window and one display loop for
the whole announcement. A decoder thread walks the clip list and pushes decoded
frames into a bounded queue; the display loop pops frames on a fixed clock and
never learns where one clip ended and the next began. The queue *is* the double
buffer, held at frame granularity rather than file granularity. A second thread
opens clip N+1 while clip N is still decoding, so file-open latency never reaches
the queue, and the loop will not start until the buffer has filled.

**2. Concat render** (`concat.py`) — ffmpeg joins the clips into a single MP4 with
`-c copy`, a remux rather than a re-encode. If there is one file, there is no
boundary left to stumble on. 21 clips render in ~96 ms, and results are cached by
content hash, so the second announcement of the same train is free. This is the
backend the browser console uses, and the one to hand Unreal.

Use the pipeline when clips change often; use concat for a fixed announcement set
or when audio must stay in sync.

### Measured

| | clip-list pipeline | concat |
|---|---|---|
| Sequence generation | 0.28 ms | 0.28 ms |
| Video lookup | 0.14 ms | 0.14 ms |
| Render | — | 96 ms (0.5 ms cached) |
| Preload before first frame | 368 ms | 86 ms |
| Mean frame interval | 33.33 ms | 33.33 ms |
| **Worst transition** | **33.34 ms** | **0 ms** (no boundaries) |
| Dropped frames | 0 | 0 |

Soak: 168 clips / 167 boundaries / 117 s continuous — worst transition 33.34 ms,
zero dropped frames, zero buffer starvations.

A transition equal to the frame interval means the boundary cost nothing beyond
one ordinary frame. There is no black frame, no re-open, no flicker, because
nothing is opened or closed at the boundary.

---

## Clip preparation

Mismatched clips are the usual cause of a hitch. `python cli.py validate` reports
resolution, fps, codec, pixel format, and audio deviations, and whether the set is
stream-copy concat safe. `--normalize` rewrites the offenders into
`videos_normalized/`.

For real footage, also make sure each clip **starts and ends on the signer's rest
pose**. Frame-accurate joins do not help if the hands teleport between words —
that is a recording problem, not a playback one, and it is the thing most likely
to make an otherwise perfect sequence look wrong.

---

## Unreal Engine

Displays connect to Python, not the other way round. A station screen may reboot,
lose its lease, or move address, and a client that reconnects on its own is much
less operational trouble than a server that has to rediscover it.

```
operator console / CLI
        |
        v
AnnouncementServer  :9099  ── newline-delimited JSON ──>  Unreal display(s)
        ^                   <── ack / state / pong ──
        |
   rendered MP4 served over http for remote displays
```

Unreal receives an already-resolved sequence and does no text processing, no
fallback logic, and no directory scanning:

```json
{"type":"announce","announcement_id":"ANN_D8ADBDBC",
 "input":"Attention train number 12553 Vaishali Express arriving platform number 1",
 "gloss":"ATTENTION TRAIN 12553 VAISHALI EXPRESS PLATFORM 1 ARRIVE",
 "rendered_file":"/srv/slvs/build/seq_cf563b40.mp4",
 "rendered_url":"http://10.0.0.5:8080/media?f=seq_cf563b40.mp4",
 "sequence":["/srv/slvs/videos/attention.mp4","..."],
 "clip_count":21,"duration":14.7,"ready":true}
```

**Play `rendered_file`, not `sequence`.** Both are sent, but `UMediaPlayer::
OpenSource` has real load latency — rebuilding the clip sequencing in Unreal
reintroduces exactly the gap the backend exists to remove. The clips are already
concatenated into one MP4; open that and there are no boundaries left.

What the server handles, because a station is not a demo:

| | |
|---|---|
| Multiple displays | Broadcast by default, or target one by name |
| A second announcement mid-play | Queued, sent automatically on `finished` |
| A display that reboots mid-announcement | Resent with `resume_offset`, so it joins in progress instead of sitting blank |
| A display that dies without reporting | Dropped on heartbeat timeout; the queue advances rather than stalling |
| A duplicate after reconnect | Ignored by id, unless it carries `resume_offset` |
| A remote display | `rendered_url` over http, since an absolute local path means nothing across the network |

### Testing without Unreal

`tools/mock_display.py` speaks the same protocol the plugin does:

```bash
python cli.py serve                                   # terminal 1
python tools/mock_display.py --name PF1 --realtime    # terminal 2
python tools/mock_display.py --name PF2 --flaky       # terminal 3, drops the link
```

Keep it after Unreal exists. When a display misbehaves, run the mock beside it
and see which of the two is wrong.

### The plugin

`unreal/SLVSDisplay/` — a Game Instance Subsystem that owns the socket, reads on
a worker thread, and marshals to the game thread before raising Blueprint events.
Setup and MediaPlayer wiring in `unreal/README.md`.

**It is written but not compiled.** The Python half of the protocol is tested,
including reconnect and queueing; the C++ is written against the UE 5.3 API and
has never been through a build. Prove the backend with the mock first, then
budget time for compile errors in the plugin.

---

## Status

Phases 1–5 are implemented and tested (indexing, tokenization, number handling,
character fallback, sequence generation and validation, seamless playback,
performance measurement, logging). Phase 6 has its interface in place.

The ISL grammar pass is implemented and tested, but gated off pending review.
The Unreal transport is implemented and tested on the Python side; the plugin
itself is uncompiled.

Not yet done, and each is a real piece of work:

- **Validation of the grammar rules by deaf ISL users.** This is the blocker on
  turning the pass on. `cli.py explain` exists to make that review possible
  without reading code.
- **Multi-clause announcements.** The reorderer treats the input as one clause.
  "Train 12553 is arriving at platform 1 and train 12009 is delayed" needs a
  clause splitter before reordering, or the two predicates collide.
- **Transliteration for fingerspelling.** `vaishali` currently spells the Roman
  letters. Indian station names likely need a Devanagari or ISL manual-alphabet
  mapping, not `str` iteration.
- **Non-manual markers.** ISL carries negation, questions, and topic marking on
  the face and body, not only in sign order. A clip-concatenation system cannot
  represent this at all — it is an argument for a signing avatar in Unreal rather
  than pre-recorded clips, and worth deciding early.
- **Compiling and running the Unreal plugin**, and specifically testing the
  resume path: seeks land on keyframes, and the concat step writes one per
  second, so a resumed announcement can start up to a second off.
- **Live announcement feed.** Currently a person types the sentence.
