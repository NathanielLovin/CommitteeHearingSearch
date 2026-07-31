#!/usr/bin/env python3
"""Fetch hearing audio for the transcription proof-of-concept.

Two very different sources, which is the whole point of this script:

- **House** hearings are on YouTube. `yt-dlp -f 139` pulls the 49 kbps m4a
  audio-only rendition directly: a 114-minute hearing is 40 MB and lands in
  about 7 seconds. Format extraction needs yt-dlp's `android_vr` player client,
  which it now selects on its own.
- **Senate** hearings are on ISVP, whose master playlist offers exactly one
  muxed 712 kbps 1280x720 rendition and no audio-only variant (verified on
  commerce and finance). So the segments have to come down in full and ffmpeg
  strips the video: `-vn -c:a copy` remuxes the existing AAC without
  re-encoding. Expect ~700 MB of transfer for a 2-hour hearing and a ~70 MB
  m4a out the other end.

Both paths converge on `<outdir>/<key>.m4a`, which is what `upload_audio.py`
pushes to the Modal volume.

Usage:
    python download_audio.py                    # every POC hearing
    python download_audio.py house_judiciary_20260722 senate_finance071626
    python download_audio.py --manifest ec_hearings.json -j 8
    python download_audio.py --outdir audio --force
"""

from __future__ import annotations

import argparse
import concurrent.futures as cf
import json
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import requests  # noqa: E402
from tqdm import tqdm  # noqa: E402

import download_captions as dc  # noqa: E402  (reuses the ISVP account-id lookup)
import manifest  # noqa: E402
from poc_hearings import POC, BY_KEY  # noqa: E402

YTDLP = shutil.which("yt-dlp") or str(Path.home() / ".local/bin/yt-dlp")
FFMPEG = shutil.which("ffmpeg") or "/opt/homebrew/bin/ffmpeg"

# 139 is the 49 kbps m4a. Whisper resamples to 16 kHz mono regardless, so the
# higher-bitrate 140 buys nothing but transfer time. `bestaudio` is a fallback
# in case a given upload lacks 139.
YT_FORMAT = "139/bestaudio[ext=m4a]/bestaudio"


def run(cmd, **kw):
    """Run a subprocess, surfacing the tail of stderr on failure."""
    proc = subprocess.run(cmd, capture_output=True, text=True, **kw)
    if proc.returncode != 0:
        tail = (proc.stderr or proc.stdout or "").strip().splitlines()
        raise RuntimeError(f"{cmd[0]} failed: " + (tail[-1] if tail else "no output"))
    return proc.stdout


def probe_duration(path: Path) -> float | None:
    """Read the container duration so the manifest can record it."""
    ffprobe = shutil.which("ffprobe") or "/opt/homebrew/bin/ffprobe"
    try:
        out = run([ffprobe, "-v", "error", "-show_entries", "format=duration",
                   "-of", "default=nw=1:nk=1", str(path)])
        return round(float(out.strip()), 1)
    except Exception:
        return None


def fetch_youtube(entry: dict, dest: Path) -> None:
    run([
        YTDLP,
        "-f", YT_FORMAT,
        "--no-warnings", "--no-progress",
        "-o", str(dest),
        f"https://www.youtube.com/watch?v={entry['video_id']}",
    ])


def fetch_isvp(entry: dict, dest: Path, session: requests.Session) -> None:
    """Build the HLS URL the same way download_captions.py does, then strip audio.

    The account id is per-committee and is scraped live rather than hardcoded,
    so this reuses that module instead of duplicating the table.
    """
    comm, filename = entry["comm"], entry["filename"]
    master = f"{dc.HLS_BASE}/{dc.account_id(comm, session)}/{comm}/{filename}/master.m3u8"

    resp = session.get(master, timeout=30)
    resp.raise_for_status()
    if "#EXTM3U" not in resp.text:
        raise RuntimeError(f"not a playlist: {master}")

    run([
        FFMPEG, "-hide_banner", "-loglevel", "error", "-y",
        "-i", master,
        "-vn",            # drop the video stream
        "-c:a", "copy",   # keep the AAC as-is; no re-encode
        str(dest),
    ])


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("keys", nargs="*", help="POC keys to fetch (default: all)")
    ap.add_argument("--outdir", default=str(Path(__file__).parent / "audio"))
    ap.add_argument("--force", action="store_true", help="re-download existing files")
    ap.add_argument(
        "--manifest",
        help="crawl_energycommerce.py or audio/manifest.json to use instead of "
        "the POC set",
    )
    ap.add_argument(
        "--include-poc",
        action="store_true",
        help="don't exclude the six POC hearings from a manifest",
    )
    # 4, not 8: at 8 parallel pulls YouTube throttled and 8 of 127 hearings
    # failed, each with a plain "Video unavailable"-style error rather than a
    # rate-limit signal. All 8 succeeded on a retry at 4.
    ap.add_argument("-j", "--jobs", type=int, default=4, help="parallel downloads")
    args = ap.parse_args()

    if args.manifest:
        wanted = manifest.load(args.manifest, include_poc=args.include_poc)
        if args.keys:
            wanted = [e for e in wanted if e["key"] in set(args.keys)]
    elif args.keys:
        unknown = [k for k in args.keys if k not in BY_KEY]
        if unknown:
            print(f"unknown keys: {', '.join(unknown)}", file=sys.stderr)
            print(f"available: {', '.join(BY_KEY)}", file=sys.stderr)
            return 2
        wanted = [BY_KEY[k] for k in args.keys]
    else:
        wanted = POC

    outdir = Path(args.outdir)
    outdir.mkdir(parents=True, exist_ok=True)

    session = requests.Session()
    session.headers["User-Agent"] = dc.UA

    manifest_path = outdir / "manifest.json"
    manifest = {}
    if manifest_path.exists():
        manifest = json.loads(manifest_path.read_text())

    failures = []
    lock = threading.Lock()
    bar = tqdm(
        total=len(wanted),
        unit="hearing",
        desc="audio",
        # Per-item detail goes through tqdm.write so the bar stays on its own
        # line; the postfix carries the running totals worth watching.
        bar_format="{l_bar}{bar}| {n_fmt}/{total_fmt} [{elapsed}<{remaining}] {postfix}",
    )
    totals = {"mb": 0.0, "minutes": 0.0, "have": 0, "failed": 0}

    def note_progress() -> None:
        bar.set_postfix_str(
            f"{totals['mb'] / 1000:.1f} GB, {totals['minutes'] / 60:.0f} h audio, "
            f"{totals['have']} cached, {totals['failed']} failed"
        )

    def one(entry) -> None:
        key = entry["key"]
        dest = outdir / f"{key}.m4a"

        if dest.exists() and not args.force:
            with lock:
                totals["have"] += 1
                totals["mb"] += dest.stat().st_size / 1e6
                bar.update(1)
                note_progress()
            return

        started = time.time()
        try:
            if entry["source"] == "youtube":
                fetch_youtube(entry, dest)
            else:
                fetch_isvp(entry, dest, session)
        except Exception as exc:
            with lock:
                totals["failed"] += 1
                failures.append((key, str(exc)))
                bar.write(f"  ! {key}: {exc}")
                bar.update(1)
                note_progress()
            dest.unlink(missing_ok=True)
            return

        size_mb = dest.stat().st_size / 1e6
        dur = probe_duration(dest)
        elapsed = time.time() - started
        with lock:
            totals["mb"] += size_mb
            totals["minutes"] += (dur or 0) / 60
            bar.write(
                f"  {key}  {size_mb:>4.0f} MB  "
                f"{(dur or 0) / 60:>4.0f} min  {elapsed:>4.0f}s  "
                f"{entry['title'][:44]}"
            )
            bar.update(1)
            note_progress()
            manifest[key] = {
                **{k: v for k, v in entry.items() if k != "note"},
                "audio": dest.name,
                "bytes": dest.stat().st_size,
                "duration_s": dur,
                "note": entry.get("note", ""),
            }

    # YouTube pulls are small (~40 MB) and parallelize cleanly. The ISVP path
    # transfers a muxed ~700 MB stream per hearing to keep the audio, so those
    # run one at a time regardless of -j.
    yt = [e for e in wanted if e["source"] == "youtube"]
    isvp = [e for e in wanted if e["source"] != "youtube"]
    if yt:
        with cf.ThreadPoolExecutor(max(1, args.jobs)) as ex:
            list(ex.map(one, yt))
    for entry in isvp:
        one(entry)
    bar.close()

    manifest_path.write_text(json.dumps(manifest, indent=1) + "\n")
    print(f"\nmanifest: {manifest_path}  ({len(manifest)} hearings)")

    if failures:
        print("\nfailed:", file=sys.stderr)
        for key, why in failures:
            print(f"  {key}: {why}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
