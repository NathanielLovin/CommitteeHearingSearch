#!/usr/bin/env python3
"""Build the frontend's demo index by running the real chunker.

This calls `chunk_captions.chunk_hearing` directly rather than flattening turns
itself, so the records the UI renders are the same shape the ColBERT index will
return — same `chunk_id`, `speaker_name`, `speaker_role`, `speaker_confidence`,
`start_seconds`, `meeting_url`. If the chunk schema changes, this follows it
automatically instead of drifting.

One field is added that the chunker does not carry: **`video_id`**. Deep-linking
a hit to the moment in the video needs the YouTube id, and chunk metadata only
has `meeting_url` (the committee's event page). It is joined here from
`House/audio/manifest.json`, keyed by `caption_name`. Without it a result can
only link to the hearing page, so if the search backend is to support
"watch at 1:24:07" it needs `video_id` in the index too.

Usage:
    uv run python build_demo_index.py
    uv run python build_demo_index.py --max-chunks 3000
"""

from __future__ import annotations

import argparse
import json
import sys
from argparse import Namespace
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT))

import chunk_captions as cc  # noqa: E402

TURNS_DIR = ROOT / "House" / "turns"
AUDIO_MANIFEST = ROOT / "House" / "audio" / "manifest.json"
OUT = HERE / "public" / "hearing_turns.json"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--target-words", type=int, default=cc.TARGET_WORDS)
    ap.add_argument("--max-words", type=int, default=cc.MAX_WORDS)
    ap.add_argument("--min-words", type=int, default=cc.MIN_WORDS)
    ap.add_argument("--overlap-words", type=int, default=cc.OVERLAP_WORDS)
    ap.add_argument(
        "--max-chunks",
        type=int,
        default=None,
        help="cap the bundle — the browser downloads this whole file",
    )
    args = ap.parse_args()

    files = sorted(TURNS_DIR.glob("*.json"))
    if not files:
        print(f"no named transcripts in {TURNS_DIR} — run assign_speakers.py first")
        return 1

    manifest = {}
    if AUDIO_MANIFEST.exists():
        manifest = json.loads(AUDIO_MANIFEST.read_text())

    # `chunk_hearing` reads its knobs off an args namespace; `prefix_title` stays
    # off because the UI renders the title itself, and `clean=None` keeps the
    # per-source default (dedup on for Senate captions, off for WhisperX).
    chunk_args = Namespace(
        target_words=args.target_words,
        max_words=args.max_words,
        min_words=args.min_words,
        overlap_words=args.overlap_words,
        prefix_title=False,
        clean=None,
    )

    index = cc.load_index()
    house = cc.load_house_index()

    records = []
    for path in files:
        try:
            chunks = cc.chunk_hearing(path, index, house, chunk_args)
        except Exception as exc:
            print(f"error: {path.name}: {exc}", file=sys.stderr)
            continue
        for rec in chunks:
            entry = manifest.get(rec["caption_name"], {})
            rec["video_id"] = entry.get("video_id")
            # The chunker's `meeting_url` is authoritative where it resolved one;
            # the manifest's page is the fallback for hearings the House index
            # could not match by committee+date.
            rec["meeting_url"] = rec.get("meeting_url") or entry.get("page")
            records.append(rec)

    records.sort(key=lambda r: (r.get("date") or "", r.get("start_seconds") or 0))
    if args.max_chunks:
        records = records[: args.max_chunks]

    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(records))

    hearings = len({r["caption_name"] for r in records})
    linked = sum(1 for r in records if r.get("video_id"))
    named = sum(1 for r in records if r.get("speaker_name"))
    size_mb = OUT.stat().st_size / 1e6
    print(f"{len(records)} chunks from {hearings} hearings -> {OUT} ({size_mb:.1f} MB)")
    print(f"  {linked} deep-linkable, {named} with a roster name")
    if size_mb > 5:
        print(
            "  warning: the browser downloads this whole file — consider "
            "--max-chunks or standing up the real index"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
