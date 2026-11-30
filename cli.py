#!/usr/bin/env python3
"""Command line front end.

    python cli.py sequence "Attention train number 12553 Vaishali Express arriving platform number 1"
    python cli.py play     "Attention train number 12553 ..."
    python cli.py play     "..." --backend concat
    python cli.py validate
    python cli.py index
    python cli.py bench    "..." --runs 5
    python cli.py export   "..." --out data/payloads
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from slvs import concat, media
from slvs.app import SequencerApp
from slvs.bridge import write_payload
from slvs.config import CONFIG
from slvs.sequence import format_preview

DEMO = "Attention train number 12553 Vaishali Express arriving platform number 1"


def cmd_index(app: SequencerApp, args) -> int:
    stats = app.index.stats
    print(f"video directory : {app.config.video_dir}")
    print(f"files scanned   : {stats.files_scanned}")
    print(f"index entries   : {stats.entries}")
    print(f"duplicate keys  : {stats.duplicates}")
    print(f"build time      : {stats.build_seconds * 1000:.1f} ms")
    if args.list:
        print("\nkeys:")
        for key in app.index.keys():
            print(f"  {key:<20} {app.index.get(key).name}")
    return 0


def cmd_sequence(app: SequencerApp, args) -> int:
    seq = app.build_sequence(args.text, use_grammar=args.grammar)
    if args.json:
        print(seq.to_json(absolute=args.absolute))
    else:
        print(format_preview(seq))
        print()
        print(f"generation: {seq.generation_ms:.3f} ms   lookup: {seq.lookup_ms:.3f} ms")
    return 0 if seq.ready else 2


def cmd_validate(app: SequencerApp, args) -> int:
    paths = [app.index.get(k) for k in app.index.keys()]
    report = media.validate_clips(paths, app.config.profile)
    print(report.text_report())
    if args.normalize:
        out_dir = app.config.video_dir.parent / "videos_normalized"
        print(f"\nnormalizing {len(report.deviating)} clip(s) into {out_dir} ...")
        for clip in report.deviating:
            media.normalize_clip(clip.path, out_dir / f"{clip.path.stem}.mp4", app.config.profile)
    return 0 if not report.unreadable else 2


def cmd_play(app: SequencerApp, args) -> int:
    seq = app.build_sequence(args.text, use_grammar=args.grammar)
    print(format_preview(seq))
    if not seq.clips:
        print("\nNothing to play.")
        return 2
    if seq.missing_tokens and not args.allow_missing:
        print("\nRefusing to play with unresolved tokens (use --allow-missing to override).")
        return 2

    from slvs.player import SeamlessPlayer

    if args.backend == "concat":
        rendered, timings = app.render(seq, force=args.force_render)
        print(f"\n{timings.report()}")
        print(f"  rendered file         {rendered}")
        clips = [rendered]
    else:
        clips = seq.clips

    player = SeamlessPlayer(
        width=args.width,
        height=args.height,
        prefetch_frames=app.config.prefetch_frames,
        fullscreen=args.fullscreen,
    )
    stats = player.play(clips, headless=args.headless)
    print()
    print(stats.report())
    return 0


def cmd_bench(app: SequencerApp, args) -> int:
    from slvs.player import SeamlessPlayer

    seq = app.build_sequence(args.text)
    gen_times, lookup_times = [], []
    for _ in range(args.runs):
        s = app.build_sequence(args.text)
        gen_times.append(s.generation_ms)
        lookup_times.append(s.lookup_ms)

    print(f"SEQUENCE GENERATION over {args.runs} run(s)")
    print(f"  mean generation  {sum(gen_times)/len(gen_times):.3f} ms")
    print(f"  worst generation {max(gen_times):.3f} ms")
    print(f"  mean lookup      {sum(lookup_times)/len(lookup_times):.3f} ms")
    print(f"  clips            {seq.total}")

    print("\nPLAYBACK: clip-list backend (headless)")
    stats = SeamlessPlayer(
        width=args.width, height=args.height, prefetch_frames=app.config.prefetch_frames
    ).play(seq.clips, headless=True)
    print(stats.report())

    print("\nPLAYBACK: concat backend (headless)")
    rendered, timings = app.render(seq, force=args.force_render)
    print(f"  render {timings.render_ms:.1f} ms (cached={timings.render_cached})")
    stats2 = SeamlessPlayer(
        width=args.width, height=args.height, prefetch_frames=app.config.prefetch_frames
    ).play([rendered], headless=True)
    print(stats2.report())

    if args.json_out:
        Path(args.json_out).write_text(
            json.dumps(
                {
                    "input": args.text,
                    "clips": seq.total,
                    "generation_ms": gen_times,
                    "clip_list_playback": stats.to_dict(),
                    "concat_playback": stats2.to_dict(),
                    "render_ms": timings.render_ms,
                },
                indent=2,
            ),
            encoding="utf-8",
        )
        print(f"\nwrote {args.json_out}")
    return 0


def cmd_export(app: SequencerApp, args) -> int:
    seq = app.build_sequence(args.text, announcement_id=args.id)
    rendered = None
    if args.render:
        rendered = concat.render(seq.clips, app.config.build_dir).path
    path = write_payload(seq, Path(args.out), rendered, args.base_url)
    print(path.read_text(encoding="utf-8"))
    return 0


def cmd_serve(app: SequencerApp, args) -> int:
    """Run the display server and feed it announcements from stdin."""
    from slvs.bridge import payload
    from slvs.server import AnnouncementServer

    server = AnnouncementServer(args.host, args.port, name=f"slvs/{__import__('slvs').__version__}")
    server.start()
    print(f"display server on {args.host}:{args.port}")
    print("type an announcement and press enter; :displays, :queue, :quit\n")

    try:
        while True:
            try:
                line = input("> ").strip()
            except EOFError:
                break
            if not line:
                continue
            if line in (":quit", ":q"):
                break
            if line == ":displays":
                displays = server.displays()
                if not displays:
                    print("  no displays connected")
                for d in displays:
                    print(
                        f"  {d['name']:<16} {d['state']:<9} {d['current_id'] or '-':<14}"
                        f" up {d['uptime_s']:.0f}s  seen {d['last_seen_s']:.1f}s ago"
                        + (f"  {d['detail']}" if d["detail"] else "")
                    )
                continue
            if line == ":queue":
                print(f"  {server.queue_depth} announcement(s) waiting")
                continue

            seq = app.build_sequence(line, use_grammar=args.grammar)
            if not seq.clips:
                print("  nothing to send")
                continue
            if seq.missing_tokens and not args.allow_missing:
                print(f"  refusing: unresolved {[t.token for t in seq.missing_tokens]}")
                continue
            rendered = concat.render(seq.clips, app.config.build_dir).path
            report = server.send(payload(seq, rendered, args.base_url))
            if report["queued"]:
                print(f"  queued behind the current announcement ({server.queue_depth} waiting)")
            elif report["delivered"]:
                print(f"  {seq.announcement_id} -> {', '.join(report['displays'])}")
            else:
                print("  no display connected; nothing delivered")
    except KeyboardInterrupt:
        print()
    finally:
        server.stop()
    return 0


def cmd_explain(app: SequencerApp, args) -> int:
    """Show every grammar decision, for review by an ISL consultant."""
    from slvs.tokenizer import tokenize

    if not app.grammar.active:
        print(f"no grammar rules loaded (expected at {app.config.grammar_rules})")
        return 2
    result = app.grammar.apply(tokenize(args.text))
    print(result.explain())

    seq = app.build_sequence(args.text, use_grammar=True)
    print()
    print("RESOLVES TO")
    for i, path in enumerate(seq.clips, 1):
        print(f"  {i:>3}. {path.name}")
    if seq.missing_tokens:
        print("\nMissing video:")
        for tok in seq.missing_tokens:
            print(f'  "{tok.token}"  - {tok.detail}')
    print(f"\n  {seq.total} clips, {seq.status_line}")
    print(
        "\nThese rules are unvalidated. Edit "
        f"{app.config.grammar_rules.name} and re-run to review changes."
    )
    return 0


def cmd_compare(app: SequencerApp, args) -> int:
    """Literal English order beside ISL order, for side-by-side review."""
    literal = app.build_sequence(args.text, use_grammar=False)
    isl = app.build_sequence(args.text, use_grammar=True)

    print(f"Announcement: {args.text}\n")
    if isl.grammar:
        print(f"  ISL gloss   : {' '.join(g.upper() for g in isl.grammar.glosses)}\n")

    left = [p.name for p in literal.clips]
    right = [p.name for p in isl.clips]
    width = max((len(n) for n in left), default=10) + 2
    print(f"  {'LITERAL (English order)':<{width}} ISL ORDER")
    print(f"  {'-' * (width - 2):<{width}} {'-' * 20}")
    for i in range(max(len(left), len(right))):
        a = left[i] if i < len(left) else ""
        b = right[i] if i < len(right) else ""
        print(f"  {a:<{width}} {b}")
    print(f"\n  {len(left)} clips literal, {len(right)} clips ISL")
    print(f"  literal: {literal.status_line}   ISL: {isl.status_line}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="cli.py", description="Sign/gloss video sequencer")
    p.add_argument("--videos", type=Path, help="override the video directory")
    sub = p.add_subparsers(dest="command", required=True)

    s = sub.add_parser("index", help="show the video index")
    s.add_argument("--list", action="store_true")
    s.set_defaults(func=cmd_index)

    s = sub.add_parser("sequence", help="resolve a sentence into a clip sequence")
    s.add_argument("text", nargs="?", default=DEMO)
    s.add_argument("--json", action="store_true")
    s.add_argument("--absolute", action="store_true")
    s.add_argument("--grammar", action="store_true", help="apply the ISL grammar pass")
    s.set_defaults(func=cmd_sequence)

    s = sub.add_parser("explain", help="show every ISL grammar decision")
    s.add_argument("text", nargs="?", default=DEMO)
    s.set_defaults(func=cmd_explain)

    s = sub.add_parser("compare", help="literal order beside ISL order")
    s.add_argument("text", nargs="?", default=DEMO)
    s.set_defaults(func=cmd_compare)

    s = sub.add_parser("validate", help="check clips against the media profile")
    s.add_argument("--normalize", action="store_true", help="rewrite deviating clips")
    s.set_defaults(func=cmd_validate)

    s = sub.add_parser("play", help="resolve and play a sentence")
    s.add_argument("text", nargs="?", default=DEMO)
    s.add_argument("--backend", choices=("pipeline", "concat"), default="pipeline")
    s.add_argument("--headless", action="store_true", help="run the pipeline without a window")
    s.add_argument("--fullscreen", action="store_true")
    s.add_argument("--width", type=int, default=CONFIG.display_width)
    s.add_argument("--height", type=int, default=CONFIG.display_height)
    s.add_argument("--allow-missing", action="store_true")
    s.add_argument("--force-render", action="store_true")
    s.add_argument("--grammar", action="store_true", help="apply the ISL grammar pass")
    s.set_defaults(func=cmd_play)

    s = sub.add_parser("bench", help="measure generation and transition latency")
    s.add_argument("text", nargs="?", default=DEMO)
    s.add_argument("--runs", type=int, default=5)
    s.add_argument("--width", type=int, default=CONFIG.display_width)
    s.add_argument("--height", type=int, default=CONFIG.display_height)
    s.add_argument("--force-render", action="store_true")
    s.add_argument("--json-out")
    s.set_defaults(func=cmd_bench)

    s = sub.add_parser("export", help="write the Unreal payload")
    s.add_argument("text", nargs="?", default=DEMO)
    s.add_argument("--out", default=str(CONFIG.data_dir / "payloads"))
    s.add_argument("--id")
    s.add_argument("--render", action="store_true")
    s.add_argument("--base-url", help="e.g. http://10.0.0.5:8080, for a remote display")
    s.set_defaults(func=cmd_export)

    s = sub.add_parser("serve", help="run the display server for Unreal clients")
    s.add_argument("--host", default="0.0.0.0")
    s.add_argument("--port", type=int, default=9099)
    s.add_argument("--base-url", help="http base for remote displays")
    s.add_argument("--grammar", action="store_true")
    s.add_argument("--allow-missing", action="store_true")
    s.set_defaults(func=cmd_serve)

    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.videos:
        CONFIG.video_dir = args.videos
    app = SequencerApp(CONFIG)
    try:
        return args.func(app, args)
    except KeyboardInterrupt:
        print("\ninterrupted")
        return 130


if __name__ == "__main__":
    sys.exit(main())
