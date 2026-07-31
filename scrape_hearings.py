"""Scrape every registered committee's hearings and download their captions.

Two phases. First `crawl_hearings` enumerates every committee's meeting links,
then each link goes through `download_captions`. Crawling everything up front
means the caption progress bar has a real total and ETA instead of restarting
per committee.

The CSV is the join between the two phases: it maps a hearing's title and date
to the name of its caption file, which is the ISVP stream name and carries no
title in it.

    hearings/
      index.csv            committee,date,title,url,comm,caption_name,status
      commerce/
        meetings.json      full crawl records
        meetings.csv       this committee's slice of index.csv
        captions/
          commerce073026.json

Plenty of meeting pages have no video at all (business meetings, closed
sessions, anything not yet held), so a failed hearing is recorded with a status
and the run continues. Reruns skip hearings whose caption JSON already exists,
so this is resumable.

Usage:
    python scrape_hearings.py --no-captions          # just the listings
    python scrape_hearings.py commerce --limit 5     # try a few
    python scrape_hearings.py                        # everything (very long)
"""

import argparse
import csv
import json
import os

import requests
from tqdm import tqdm

import crawl_hearings
from crawl_hearings import SITES, UA, crawl, crawl_rest
from download_captions import (
    CaptionError,
    build_turns,
    fetch_captions,
    write_json,
    write_txt,
)

COLUMNS = ["committee", "date", "title", "url", "comm", "caption_name", "status"]
BAR = "{l_bar}{bar}| {n_fmt}/{total_fmt} [{elapsed}<{remaining}] {postfix}"


def write_csv(path, rows):
    with open(path, "w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=COLUMNS, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)


def listings(key, session, folder, args):
    """Phase one: one committee's meeting records, newest first."""
    site = SITES[key]
    runner = crawl_rest if site.get("source") == "rest" else crawl
    records = runner(site, session, args.max_pages, args.since)
    # Undated rows sort last rather than being dropped; a few listings render a
    # "Details" link where the date should be.
    records.sort(key=lambda r: r["date"] or "", reverse=True)
    os.makedirs(folder, exist_ok=True)
    with open(os.path.join(folder, "meetings.json"), "w", encoding="utf-8") as fh:
        json.dump(records, fh, indent=2)
    if args.limit:
        records = records[: args.limit]
    return [dict(r, committee=key, comm="", caption_name="", status="") for r in records]


def captions_for(row, session, cap_dir, jobs, want_txt):
    """Phase two: download one hearing's captions.

    Returns (comm, caption_name, status). Never raises for an ordinary
    "this hearing has no video" outcome.
    """
    try:
        comm, name, cues = fetch_captions(row["url"], session, jobs)
    except CaptionError as exc:
        msg = str(exc)
        return "", "", "no-video" if "no ISVP" in msg else f"no-captions: {msg[:80]}"
    except requests.HTTPError as exc:
        return "", "", f"http-error: {exc.response.status_code}"
    except requests.RequestException as exc:
        return "", "", f"network-error: {type(exc).__name__}"

    if not cues:
        return comm, name, "empty"

    os.makedirs(cap_dir, exist_ok=True)
    turns = build_turns(cues)
    # No .vtt: it is ~20x the size of the turns JSON and holds nothing the JSON
    # doesn't once the rolling-window duplication is collapsed. Run
    # download_captions.py directly if the raw cues are needed.
    write_json(os.path.join(cap_dir, f"{name}.json"), row["url"], comm, name, turns)
    if want_txt:
        write_txt(os.path.join(cap_dir, f"{name}.txt"), turns)
    return comm, name, "ok"


def already_downloaded(cap_dir):
    """meeting_url -> (comm, caption_name) for captions already on disk.

    Built once per committee rather than per hearing: the caption name cannot be
    derived from a listing without fetching the page, so the only way to tell
    what is already done is to read what each caption JSON says it came from.
    """
    done = {}
    if not os.path.isdir(cap_dir):
        return done
    for entry in os.scandir(cap_dir):
        if not entry.name.endswith(".json"):
            continue
        try:
            with open(entry.path, encoding="utf-8") as fh:
                payload = json.load(fh)
        except (OSError, json.JSONDecodeError):
            continue
        if payload.get("meeting_url"):
            done[payload["meeting_url"]] = (
                payload.get("comm", ""),
                payload.get("filename", ""),
            )
    return done


def crawl_all(keys, session, args):
    """Phase one over every committee. Returns (rows, failures)."""
    rows, failures = [], {}
    bar = tqdm(keys, desc="listings", unit="cmte", bar_format=BAR)
    # Route the crawl's own page-by-page logging through tqdm so it doesn't
    # tear through the bar.
    crawl_hearings.log = tqdm.write
    for key in bar:
        bar.set_postfix_str(key)
        try:
            rows.extend(listings(key, session, os.path.join(args.out, key), args))
        except Exception as exc:
            # One committee's site being down shouldn't lose the other 19.
            tqdm.write(f"{key}: FAILED {type(exc).__name__}: {exc}")
            failures[key] = f"{type(exc).__name__}: {exc}"
    crawl_hearings.log = print
    return rows, failures


def download_all(rows, session, args):
    """Phase two over every hearing, newest first, with a global bar."""
    done = {
        key: already_downloaded(os.path.join(args.out, key, "captions"))
        for key in {r["committee"] for r in rows}
    }
    counts = {}
    bar = tqdm(rows, desc="captions", unit="hearing", bar_format=BAR)
    for row in bar:
        key = row["committee"]
        cap_dir = os.path.join(args.out, key, "captions")
        if row["url"] in done[key]:
            row["comm"], row["caption_name"] = done[key][row["url"]]
            row["status"] = "existing"
        else:
            row["comm"], row["caption_name"], row["status"] = captions_for(
                row, session, cap_dir, args.jobs, args.txt
            )
        kind = row["status"].split(":")[0]
        counts[kind] = counts.get(kind, 0) + 1
        ok = counts.get("ok", 0) + counts.get("existing", 0)
        bar.set_postfix_str(f"{key} ok={ok} {row['caption_name'] or kind}")
    return counts


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("committees", nargs="*", help="default: all registered")
    ap.add_argument("-o", "--out", default="hearings")
    ap.add_argument("--max-pages", type=int, default=500)
    ap.add_argument(
        "--since",
        default="2025-01-01",
        help="ISO date; stop once a page predates it (default: 119th Congress)",
    )
    ap.add_argument("--limit", type=int, help="only the N newest per committee")
    ap.add_argument(
        "--no-captions",
        dest="captions",
        action="store_false",
        help="crawl the listings only",
    )
    ap.add_argument("--txt", action="store_true", help="also write readable transcripts")
    ap.add_argument("-j", "--jobs", type=int, default=12)
    args = ap.parse_args()

    keys = args.committees or sorted(SITES)
    unknown = [k for k in keys if k not in SITES]
    if unknown:
        raise SystemExit(
            f"unknown committee(s): {', '.join(unknown)}; "
            f"registered: {', '.join(sorted(SITES))}"
        )

    session = requests.Session()
    session.headers["User-Agent"] = UA
    os.makedirs(args.out, exist_ok=True)

    rows, failures = crawl_all(keys, session, args)
    rows.sort(key=lambda r: (r["date"] or "", r["committee"]), reverse=True)
    counts = download_all(rows, session, args) if args.captions else {}

    for key in keys:
        mine = [r for r in rows if r["committee"] == key]
        if mine:
            write_csv(os.path.join(args.out, key, "meetings.csv"), mine)
    index = os.path.join(args.out, "index.csv")
    write_csv(index, rows)

    print(f"\n{len(rows)} meetings -> {index}")
    if args.captions:
        got = counts.get("ok", 0) + counts.get("existing", 0)
        print(f"captions for {got}/{len(rows)}")
        for kind, n in sorted(counts.items(), key=lambda x: -x[1]):
            print(f"  {kind:16}{n}")
        names = [r["caption_name"] for r in rows if r["caption_name"]]
        if len(names) != len(set(names)):
            print(f"warning: {len(names) - len(set(names))} duplicate caption names")
    undated = sum(1 for r in rows if not r["date"])
    if undated:
        print(f"warning: {undated} rows have no parseable date")
    if failures:
        raise SystemExit(f"{len(failures)} committee(s) failed: {', '.join(failures)}")


if __name__ == "__main__":
    main()
