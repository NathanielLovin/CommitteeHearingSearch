#!/usr/bin/env python3
"""Crawl House Energy & Commerce hearings — the one committee HTML scraping can't reach.

E&C runs a Next.js front end over Strapi. Its `/calendars` page renders events
client-side, so nothing useful is in the HTML and `__NEXT_DATA__` carries only
the filter options. Three things make it work anyway:

1. **The listing is a POST, not a GET.** `POST /api/events` with a JSON body of
   `{start, end, offset, limit}` returns the full event objects — title, slug,
   ISO start, room, subcommittee, agenda with witnesses. `GET /api/events`
   also returns 200 but is a fixed dump of the *oldest* 120 events (back to a
   mis-keyed 1969 record) and ignores every query parameter, which makes it
   look like a broken endpoint rather than the wrong one.

2. **The Content-Type must be `text/plain`.** The site's `fetch()` posts a bare
   string body, so the route never sees `application/json` — and it answers a
   correctly-shaped `application/json` request with a bare **500**. Same body,
   same headers, same cookies: `text/plain;charset=UTF-8` returns 200 and
   `application/json` returns 500. That 500 is what makes this look
   Playwright-only when it isn't.

3. **Detail pages are `/events/<slug>`, not `/calendars/<slug>`.** Only the
   former is server-rendered with the event in `__NEXT_DATA__` — including the
   YouTube embed and the witness list. `/calendars/<slug>` returns 200 for any
   slug at all (Next.js catch-all) and ships an empty shell, so a status check
   alone will happily confirm a page that has no data in it.

Usage:
    python crawl_energycommerce.py -o ec_hearings.json
    python crawl_energycommerce.py --since 2025-01-01 --video
"""

from __future__ import annotations

import argparse
import csv
import json
import re
import sys
from datetime import date, datetime, timedelta

import requests

API = "https://energycommerce.house.gov/api/events"
EVENT_URL = "https://energycommerce.house.gov/events/{slug}"
UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0 Safari/537.36"
)
YT_RE = re.compile(r"(?:embed/|watch\?v=|youtu\.be/|/live/)([A-Za-z0-9_-]{11})")

# The API caps a response well below this; the window loop is what guarantees
# full coverage, and a generous limit just means fewer round trips.
PAGE_LIMIT = 200


def fetch_window(session, start: date, end: date) -> list[dict]:
    body = json.dumps(
        {
            "start": f"{start.isoformat()}T00:00:00.000Z",
            "end": f"{end.isoformat()}T23:59:59.999Z",
            "offset": 0,
            "limit": PAGE_LIMIT,
        }
    )
    resp = session.post(
        API,
        data=body.encode(),
        # Not application/json — see the module docstring. This is the whole
        # trick, and getting it wrong returns 500, not a validation error.
        headers={"Content-Type": "text/plain;charset=UTF-8"},
        timeout=45,
    )
    resp.raise_for_status()
    return resp.json()["events_connection"]["nodes"]


def crawl(since: date, until: date, session) -> list[dict]:
    """Walk the range in quarters, since one window is capped by PAGE_LIMIT."""
    seen: dict[str, dict] = {}
    cursor = since
    while cursor <= until:
        window_end = min(cursor + timedelta(days=90), until)
        rows = fetch_window(session, cursor, window_end)
        print(
            f"  {cursor} .. {window_end}: {len(rows)} events", file=sys.stderr
        )
        for e in rows:
            if e.get("documentId"):
                seen[e["documentId"]] = e
        cursor = window_end + timedelta(days=1)
    return sorted(seen.values(), key=lambda e: e.get("startDatetime") or "")


def witnesses_from(event: dict) -> list[str]:
    """Pull witness names out of the agenda's markdown blobs.

    The agenda `info` is markdown with bolded names followed by a title:
    `**Daniel Castro**, President, Information Technology and Innovation
    Foundation`. Anything else bolded (section headers like `**Witnesses:**`)
    is dropped.
    """
    names = []
    for item in event.get("agenda") or []:
        for bold in re.findall(r"\*\*([^*]+)\*\*", item.get("info") or ""):
            name = bold.strip().rstrip(":")
            if name.lower() in {"witnesses", "witness", "majority memorandum"}:
                continue
            if 3 <= len(name) <= 60 and " " in name:
                names.append(name)
    return list(dict.fromkeys(names))


def enrich(session, event: dict) -> dict:
    """Fetch the detail page for the video id, which the listing lacks."""
    url = EVENT_URL.format(slug=event["slug"])
    try:
        resp = session.get(url, timeout=45)
        resp.raise_for_status()
    except requests.RequestException as exc:
        return {"page": url, "video_id": None, "error": str(exc)[:80]}

    match = re.search(r'id="__NEXT_DATA__"[^>]*>(.*?)</script>', resp.text, re.S)
    if not match:
        return {"page": url, "video_id": None}
    props = json.loads(match.group(1)).get("props", {}).get("pageProps", {})
    detail = props.get("event") or {}
    blob = json.dumps(detail)
    found = YT_RE.search(blob)
    return {"page": url, "video_id": found.group(1) if found else None}


def main() -> int:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument("--since", default="2025-01-01", help="ISO date (default: 119th)")
    ap.add_argument("--until", default=None, help="ISO date (default: today)")
    ap.add_argument("-o", "--out", default="ec_hearings.json")
    ap.add_argument(
        "--video",
        action="store_true",
        help="fetch each detail page for its YouTube id (one request per event)",
    )
    args = ap.parse_args()

    since = date.fromisoformat(args.since)
    until = date.fromisoformat(args.until) if args.until else date.today()

    session = requests.Session()
    session.headers["User-Agent"] = UA

    print(f"crawling energycommerce {since} .. {until}", file=sys.stderr)
    events = crawl(since, until, session)

    rows = []
    for e in events:
        committee = e.get("committee") or {}
        row = {
            "date": (e.get("startDatetime") or "")[:10],
            "time_utc": (e.get("startDatetime") or "")[11:16],
            "title": e.get("title"),
            "subcommittee": committee.get("name"),
            "subcommittee_slug": committee.get("slug"),
            "location": e.get("location"),
            "cancelled": bool(e.get("isCancelled")),
            "slug": e.get("slug"),
            "url": EVENT_URL.format(slug=e.get("slug")),
            "witnesses": witnesses_from(e),
            "document_id": e.get("documentId"),
        }
        if args.video:
            row.update(enrich(session, e))
        rows.append(row)

    with open(args.out, "w") as fh:
        json.dump(rows, fh, indent=1)
        fh.write("\n")

    csv_path = args.out.rsplit(".", 1)[0] + ".csv"
    with open(csv_path, "w", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(
            ["date", "subcommittee_slug", "title", "url", "video_id", "n_witnesses"]
        )
        for r in rows:
            writer.writerow(
                [
                    r["date"],
                    r["subcommittee_slug"] or "",
                    r["title"],
                    r["url"],
                    r.get("video_id") or "",
                    len(r["witnesses"]),
                ]
            )

    from collections import Counter

    print(f"\n{len(rows)} events -> {args.out}, {csv_path}", file=sys.stderr)
    for slug, n in Counter(r["subcommittee_slug"] for r in rows).most_common():
        print(f"  {str(slug):28} {n}", file=sys.stderr)
    if args.video:
        have = sum(1 for r in rows if r.get("video_id"))
        print(f"  video id found: {have}/{len(rows)}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
