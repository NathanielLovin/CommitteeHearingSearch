"""Single source of truth for which hearings the pipeline operates on.

Three scripts need the same list — `download_audio.py`, `modal_whisperx.py`,
`assign_speakers.py` — and each accepts `--manifest`. Two file shapes are
accepted, distinguished by their top-level JSON type:

- **a list** — `crawl_energycommerce.py` output (`ec_hearings.json`). Rows are
  raw crawl records, so keys get derived and video-less events dropped.
- **a dict** — `audio/manifest.json`, written by `download_audio.py` and keyed
  by the derived key. This is the better input downstream because it also
  carries `duration_s` and the audio filename, and it only contains hearings
  whose audio actually landed.

With no `--manifest`, the six-hearing POC set is used, so existing invocations
keep working unchanged.
"""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

from poc_hearings import POC

HERE = Path(__file__).resolve().parent
AUDIO_MANIFEST = HERE / "audio" / "manifest.json"


def derive_key(row: dict) -> str:
    """Stable per-hearing key: `house_ec_<subcommittee>_<YYYYMMDD>_<hash>`.

    The 6-hex-char slug hash is load-bearing, not decoration: two Health
    hearings share 2026-07-15, so subcommittee-plus-date collides and one would
    silently overwrite the other's audio and transcript. Slugs are unique across
    the whole crawl, and hashing keeps the key short and stable between runs.
    """
    stamp = (row.get("date") or "").replace("-", "")
    sub = row.get("subcommittee_slug") or "unknown"
    digest = hashlib.md5(row["slug"].encode()).hexdigest()[:6]
    return f"house_ec_{sub}_{stamp}_{digest}"


def from_crawler(rows: list[dict], quiet: bool = False) -> list[dict]:
    """Convert crawl records into pipeline entries, dropping video-less events."""
    entries, skipped = [], []
    for row in rows:
        if not row.get("video_id"):
            skipped.append(row)
            continue
        sub = row.get("subcommittee_slug") or "unknown"
        entries.append(
            {
                "key": derive_key(row),
                "chamber": "house",
                "committee": f"energycommerce/{sub}",
                "source": "youtube",
                "video_id": row["video_id"],
                "page": row.get("url"),
                "title": row.get("title") or "",
                # The committee publishes its own witness list in the event
                # agenda. Carried through so the naming step can use it as
                # roster input instead of inferring names from the transcript.
                "witnesses": row.get("witnesses") or [],
                "note": "",
            }
        )
    if skipped and not quiet:
        print(f"  {len(skipped)} event(s) have no video id:", file=sys.stderr)
        for row in skipped:
            print(f"    {row['date']}  {(row.get('title') or '')[:60]}", file=sys.stderr)
    return entries


def load(
    path: str | Path | None = None,
    quiet: bool = False,
    include_poc: bool = False,
) -> list[dict]:
    """Load pipeline entries from a manifest, or the POC set when path is None.

    `audio/manifest.json` accumulates every hearing ever downloaded, so it holds
    the six POC hearings alongside the E&C corpus. Those are excluded by default
    when loading a manifest — they have already been transcribed and named, and
    two of them are the labeled Senate hearings used for scoring, so re-running
    them would overwrite the results being measured against. Pass
    `include_poc=True` to keep them.
    """
    if path is None:
        return list(POC)

    data = json.loads(Path(path).read_text())
    if isinstance(data, list):
        entries = from_crawler(data, quiet=quiet)
    else:
        # audio/manifest.json — already keyed and already filtered to real audio.
        entries = list(data.values())

    if not include_poc:
        poc_keys = {h["key"] for h in POC}
        dropped = [e for e in entries if e["key"] in poc_keys]
        entries = [e for e in entries if e["key"] not in poc_keys]
        if dropped and not quiet:
            print(
                f"  excluding {len(dropped)} POC hearing(s) already processed "
                "(pass --include-poc to keep them)",
                file=sys.stderr,
            )
    return entries


def by_key(entries: list[dict]) -> dict[str, dict]:
    return {e["key"]: e for e in entries}
