# Unreal integration

## Status: written, not compiled

This plugin is written against the UE 5.3 API and has not been built or run.
The Python side of the protocol *is* tested, including reconnect and queueing —
see `tests/test_protocol.py` and `tools/mock_display.py`. Expect to spend an
afternoon on compile errors here; the protocol itself should not surprise you.

Before touching Unreal, prove the backend works:

```bash
python cli.py serve                          # terminal 1
python tools/mock_display.py --name PF1 --realtime   # terminal 2
```

Then type an announcement in terminal 1. The mock speaks the same protocol the
plugin does, so when something misbehaves later you can run it alongside Unreal
and see which of the two is wrong.

---

## Install

1. Copy `SLVSDisplay/` into your project's `Plugins/` folder.
2. Regenerate project files, rebuild.
3. Enable **SLVS Display** in Edit → Plugins.

Connect from Blueprint (Game Instance, on Init):

```
Get Game Instance Subsystem (SLVS Display Subsystem)
  -> Connect (Host "10.0.0.5", Port 9099, DisplayName "PF1-North")
```

---

## Play the single file, not the playlist

The payload carries both. Use `RenderedFile` (or `RenderedUrl`).

`UMediaPlayer::OpenSource` has real load latency — that is precisely the gap the
Python backend exists to remove. Rebuilding it in Unreal by opening 21 clips in
sequence throws away the work. The backend already concatenated them into one
MP4; open that and there are no boundaries left.

Minimal Blueprint wiring on `OnAnnouncement`:

```
OnAnnouncement (Announcement)
  |
  +- Report State (Id, "loading", "single file")
  |
  +- Branch: Announcement.RenderedUrl is not empty?
  |    true  -> Media Player :: Open URL   (RenderedUrl)
  |    false -> Media Player :: Open File  (RenderedFile)
  |
  +- (bind once) OnMediaOpened
  |     -> Branch: ResumeOffset > 0 ?
  |          true -> Media Player :: Seek (ResumeOffset seconds)
  |     -> Media Player :: Play
  |     -> Report State (Id, "playing", "")
  |
  +- (bind once) OnEndReached
        -> Report State (Id, "finished", "")
```

**Report every state change.** The server queues the next announcement when it
sees `finished`. A display that plays correctly but never reports will stall the
queue for the entire station, and the symptom — announcements stop appearing
after the first one — points nowhere near the real cause.

---

## Local file vs URL

`RenderedFile` is an absolute path on the machine running Python. It works only
if Unreal is on that machine or the build directory is on a shared mount.

For a display on another machine, run the operator console with a reachable
base URL so the payload carries `rendered_url`:

```bash
python webapp.py --host 0.0.0.0
python cli.py serve --base-url http://10.0.0.5:8080
```

Then Unreal opens the URL and the file streams. Test this early — an
unopenable path fails as a blank screen, which looks exactly like every other
problem.

---

## Two things that will need attention

**Seek accuracy on resume.** When a display reconnects mid-announcement the
server sends `resume_offset`, and Unreal seeks to it. Seeking lands on a
keyframe, and the concat step writes one keyframe per second, so resume can be
up to a second off. That is fine for catching up a rebooted screen. If you need
frame-accurate resume, lower the GOP in `slvs/media.py` (`-g`) and re-normalize —
at the cost of a larger file.

**Media backend differences.** Electra, WMF, and the platform players differ in
how they report `OnMediaOpened`, how they handle seeks before the media is
ready, and whether they honour a seek issued in the same frame as `Play`. Pick
one backend, pin it in project settings, and test the resume path specifically.

---

## Protocol reference

Newline-delimited JSON, both directions. Full description in
`slvs/protocol.py`.

Server to display:

```json
{"type":"hello","protocol":1,"server":"slvs/0.5"}
{"type":"announce","announcement_id":"ANN_D8ADBDBC",
 "input":"Attention train number 12553 ...",
 "gloss":"ATTENTION TRAIN 12553 VAISHALI EXPRESS PLATFORM 1 ARRIVE",
 "rendered_file":"/srv/slvs/build/seq_cf563b40.mp4",
 "rendered_url":"http://10.0.0.5:8080/media?f=seq_cf563b40.mp4",
 "sequence":["/srv/slvs/videos/attention.mp4","..."],
 "clip_count":21,"duration":14.7,"ready":true}
{"type":"preload", ...}                     same shape, do not play
{"type":"announce", ..., "resume_offset":6.0}   join in progress
{"type":"cancel","id":"ANN_D8ADBDBC"}
{"type":"ping"}
```

Display to server:

```json
{"type":"hello","protocol":1,"display":"PF1-North",
 "capabilities":["rendered_file","rendered_url","playlist","preload"]}
{"type":"ack","id":"ANN_D8ADBDBC"}
{"type":"state","id":"ANN_D8ADBDBC","state":"playing","detail":"single file"}
{"type":"pong"}
```

`state` is one of `loading`, `playing`, `finished`, `error`, `idle`.
