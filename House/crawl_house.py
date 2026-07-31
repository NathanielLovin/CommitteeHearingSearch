#!/usr/bin/env python3
"""Crawl hearing listings for the 19 House committees that serve static HTML.

Registry-driven, like the Senate's `crawl_hearings.py` — adding a committee is
a `SITES` entry, not new logic. Energy & Commerce is deliberately absent: it
needs `crawl_energycommerce.py`, because its listing is a POST API behind a
Next.js front end (see that module's docstring).

Four listing families, established by `probe_listings.py`-style survey and
recorded in `hearing_page.md`:

- **aspx** (agriculture, edworkforce, naturalresources, smallbusiness) —
  `eventslisting.aspx` / `list.aspx`, ten rows per page, `&Page=N`.
- **evo** (armedservices, financialservices, transportation, veterans) — a
  newer theme from the same vendor at `/calendar/?EventTypeID=N`.
- **path** (appropriations, chinaselect, foreignaffairs, judiciary) — path-based
  listings, `?page=N`.
- **wp** (budget, cha, homeland, intelligence, oversight, science,
  waysandmeans) — WordPress and WordPress-shaped sites.

`EventTypeID` values are per-site and not portable: Hearings is 214 on
agriculture and armedservices but 189 on edworkforce, 309 on financialservices,
512 on naturalresources, 253/254 on smallbusiness, 541 on transportation, and
565 on veterans. Every one is recorded here rather than inferred.

Row markup differs across all four families, so rather than one selector per
theme this walks up from each detail link to its enclosing row and reads the
date out of that row's text. That is the same "selector fallbacks, not fixed
paths" approach the Senate's messiest theme needed, and it survives the House's
larger theme spread.

Usage:
    python crawl_house.py --list
    python crawl_house.py judiciary -o judiciary.json
    python crawl_house.py --all --since 2025-01-01 -o house_hearings.json
"""

from __future__ import annotations

import argparse
import csv
import json
import re
import sys
import urllib.parse as up
from datetime import date, datetime

import requests
from bs4 import BeautifulSoup

UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0 Safari/537.36"
)

# `\b` cannot terminate an ISO date match: in `2026-07-21T02:30` both `1` and
# `T` are word characters, so `\b` never fires and the match silently fails.
# That exact bug left every Senate `vevent` row dateless, which disabled the
# --since early stop and walked four archives to completion.
ISO_RE = re.compile(r"(20\d\d)-(\d{2})-(\d{2})(?!\d)")
US_RE = re.compile(r"\b(\d{1,2})/(\d{1,2})/(\d{2,4})\b")
LONG_RE = re.compile(
    r"\b(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\.?\s+"
    r"(\d{1,2}),?\s+(20\d\d)\b",
    re.I,
)
MONTHS = {
    m: i
    for i, m in enumerate(
        "jan feb mar apr may jun jul aug sep oct nov dec".split(), start=1
    )
}

# Detail-page URL shapes, per family. A listing page links plenty of other
# things (nav, press releases, PDFs), so the crawl keys on these.
DETAIL_RES = {
    "aspx": re.compile(r"eventsingle\.aspx\?eventid=\d+", re.I),
    "evo": re.compile(r"eventsingle\.aspx\?eventid=\d+", re.I),
    "path": re.compile(r"/(?:committee-activity|schedule)/[a-z\-]+/[^/?#]{6,}$", re.I),
    "wp": re.compile(
        r"/(?:hearing|event|markup)s?/[^/?#]{6,}/?$|\?ID=[0-9A-Fa-f\-]{30,}"
        r"|/20\d\d/\d{1,2}/[^/?#]{6,}",
        re.I,
    ),
}

SITES: dict[str, dict] = {
    # ---- aspx -------------------------------------------------------------
    "agriculture": {
        "family": "aspx",
        "listing": "https://agriculture.house.gov/calendar/eventslisting.aspx",
        "params": {"EventTypeID": 214, "Timeframe": "All"},
    },
    "edworkforce": {
        "family": "aspx",
        "listing": "https://edworkforce.house.gov/calendar/list.aspx",
        "params": {"EventTypeID": 189},
        # Without &Year the page is only an index of year links, no rows at all.
        "years": True,
    },
    "naturalresources": {
        "family": "aspx",
        "listing": "https://naturalresources.house.gov/calendar/eventslisting.aspx",
        "params": {"EventTypeID": 512},
    },
    "smallbusiness": {
        "family": "aspx",
        "listing": "https://smallbusiness.house.gov/calendar/eventslisting.aspx",
        # 253 is full committee, 254 subcommittee — both are hearings, and
        # taking only one silently halves the committee.
        "params": {"EventTypeID": 253},
        "extra_params": [{"EventTypeID": 254}],
    },
    # ---- evo --------------------------------------------------------------
    "armedservices": {
        "family": "evo",
        "listing": "https://armedservices.house.gov/calendar/",
        "params": {"EventTypeID": 214},
    },
    "financialservices": {
        "family": "evo",
        "listing": "https://financialservices.house.gov/Calendar/",
        "params": {"EventTypeID": 309},
    },
    "transportation": {
        "family": "evo",
        "listing": "https://transportation.house.gov/calendar/",
        "params": {"EventTypeID": 541},
    },
    "veterans": {
        "family": "evo",
        "listing": "https://veterans.house.gov/calendar/",
        "params": {"EventTypeID": 565},
        # 569 is "Virtual Hearings", a separate type that would otherwise vanish.
        "extra_params": [{"EventTypeID": 569}],
    },
    # ---- path -------------------------------------------------------------
    "appropriations": {
        "family": "path",
        "listing": "https://appropriations.house.gov/schedule/hearings",
    },
    "chinaselect": {
        "family": "path",
        "listing": "https://chinaselectcommittee.house.gov/committee-activity/hearings/all",
    },
    "foreignaffairs": {
        "family": "path",
        # `/hearings` alone shows upcoming only; `/all` is the archive.
        "listing": "https://foreignaffairs.house.gov/committee-activity/hearings/all",
    },
    "judiciary": {
        "family": "path",
        "listing": "https://judiciary.house.gov/committee-activity/hearings",
    },
    # ---- wp ---------------------------------------------------------------
    "budget": {
        "family": "wp",
        "listing": "https://budget.house.gov/hearings",
    },
    "cha": {
        "family": "wp",
        "pager": "query1",
        # Listing rows link `?ID=<GUID>`; the homepage's promo links use
        # `?ContentRecord_id=` for the same items.
        "listing": "https://cha.house.gov/hearings",
    },
    "homeland": {
        "family": "wp",
        "listing": "https://homeland.house.gov/hearings/",
    },
    "intelligence": {
        "family": "wp",
        "listing": "https://intelligence.house.gov/event-category/hearings/",
    },
    "oversight": {
        "family": "wp",
        "listing": "https://oversight.house.gov/hearing",
    },
    "science": {
        "family": "wp",
        "pager": "query1",
        "listing": "https://science.house.gov/hearings",
    },
    "waysandmeans": {
        "family": "wp",
        "listing": "https://waysandmeans.house.gov/hearings/",
    },
}

# How each family asks for page N, where N counts from 1.
#
# The `path` family is **0-indexed** — Drupal's pager renders `?page=0` for the
# first page — so passing `page=1` there lands on the *second* page and silently
# drops the newest rows. That cost judiciary its five most recent hearings,
# including one already in the POC set, while still returning 72 plausible-looking
# rows: exactly the kind of failure that reads as success.
# A site may override its family's pager with a `pager` key: row markup and
# pagination style vary independently. Science is the case that forced this —
# its rows are WordPress-shaped `/YYYY/M/slug` links, but it pages by query
# string, and WordPress's `/page/N/` 404s there.
PAGINATION = {
    "aspx": lambda url, params, n: (url, {**params, "Page": n}),
    "evo": lambda url, params, n: (url, {**params, "Page": n}),
    # Drupal's pager is 0-indexed: `?page=0` is the first page.
    "path": lambda url, params, n: (url, {**params, "page": n - 1}),
    # Same query parameter, 1-indexed: `?page=1` is the first page.
    "query1": lambda url, params, n: (url, {**params, "page": n}),
    "wp": lambda url, params, n: (
        (url.rstrip("/") + f"/page/{n}/", params) if n > 1 else (url, params)
    ),
}


def iso_date(text: str, url: str = "") -> str | None:
    """Pull a date out of row text, then out of the URL as a fallback.

    Prefers the row's own `MM/DD/YY` text over anything ISO-shaped: on the
    Senate side, judiciary's `datetime` attribute is UTC (`14:15:00Z` for a
    10:15am ET hearing) and so can name the wrong local day.
    """
    match = US_RE.search(text)
    if match:
        month, day, year = (int(g) for g in match.groups())
        year += 2000 if year < 100 else 0
        try:
            return date(year, month, day).isoformat()
        except ValueError:
            pass

    match = LONG_RE.search(text)
    if match:
        month = MONTHS[match.group(1)[:3].lower()]
        try:
            return date(int(match.group(3)), month, int(match.group(2))).isoformat()
        except ValueError:
            pass

    match = ISO_RE.search(text)
    if match:
        try:
            return date(*(int(g) for g in match.groups())).isoformat()
        except ValueError:
            pass

    # `/2026/7/slug` (science) and `-MM-DD-YYYY` slug suffixes.
    match = re.search(r"/(20\d\d)/(\d{1,2})/", url)
    if match:
        return f"{match.group(1)}-{int(match.group(2)):02d}-01"
    match = re.search(r"-(\d{2})-(\d{2})-(20\d\d)(?:\D|$)", url)
    if match:
        try:
            return date(
                int(match.group(3)), int(match.group(1)), int(match.group(2))
            ).isoformat()
        except ValueError:
            pass
    return None


def row_of(anchor):
    """Climb from a detail link to the element that holds the whole row.

    Themes disagree on what a row is — `<tr>`, `<li>`, `<article>`, or a div
    with a class nobody else uses — so this walks up a bounded number of levels
    and stops at whichever container looks row-shaped, falling back to the
    nearest block ancestor. Reading the date from the row rather than from a
    fixed selector is what lets one parser serve four families.
    """
    node = anchor
    for _ in range(6):
        parent = node.parent
        if parent is None:
            break
        node = parent
        if node.name in {"tr", "li", "article"}:
            return node
        classes = " ".join(node.get("class") or [])
        if re.search(r"item|row|event|record|listing|result", classes, re.I):
            return node
    return node


def scrape_page(html: str, base: str, family: str) -> list[dict]:
    soup = BeautifulSoup(html, "html.parser")
    detail_re = DETAIL_RES[family]
    seen: dict[str, dict] = {}

    for anchor in soup.find_all("a", href=True):
        href = anchor["href"]
        if not detail_re.search(href):
            continue
        url = up.urljoin(base, href)
        # epw-style duplicate linking (bare and `#RelatedFiles`) collapses once
        # the fragment is stripped.
        url = url.split("#")[0]
        title = re.sub(r"\s+", " ", anchor.get_text(" ", strip=True))
        row = row_of(anchor)
        row_text = re.sub(r"\s+", " ", row.get_text(" ", strip=True)) if row else ""

        # Cells are often prefixed by a visually-hidden label ("Date:"), which
        # has to come off before the value is read.
        row_text = re.sub(r"\b(Date|Time|Location|Type)\s*:", " ", row_text)

        record = {
            "title": title or None,
            "url": url,
            "date": iso_date(row_text, url),
        }
        # A row can link the same hearing twice (title and a "Details" link);
        # keep whichever gave us the longer title.
        prior = seen.get(url)
        if prior is None or len(record["title"] or "") > len(prior["title"] or ""):
            if prior and prior.get("date") and not record["date"]:
                record["date"] = prior["date"]
            seen[url] = record
    return list(seen.values())


def crawl_committee(
    name: str, session: requests.Session, since: date, max_pages: int = 40
) -> list[dict]:
    site = SITES[name]
    family = site["family"]
    base_params = site.get("params", {})
    param_sets = [base_params] + [
        {**base_params, **extra} for extra in site.get("extra_params", [])
    ]

    if site.get("years"):
        this_year = date.today().year
        param_sets = [
            {**p, "Year": y}
            for p in param_sets
            for y in range(since.year, this_year + 1)
        ]

    out: dict[str, dict] = {}
    for params in param_sets:
        previous: set[str] = set()
        pager = PAGINATION[site.get("pager", family)]
        for page in range(1, max_pages + 1):
            url, query = pager(site["listing"], params, page)
            try:
                resp = session.get(url, params=query, timeout=45)
                if resp.status_code == 404:
                    break
                resp.raise_for_status()
            except requests.RequestException as exc:
                print(f"  ! {name} page {page}: {exc}", file=sys.stderr)
                break

            rows = scrape_page(resp.text, resp.url, family)
            if not rows:
                break

            urls = {r["url"] for r in rows}
            # A clamped out-of-range page re-serves the previous one. Compare
            # against the *previous* page only: a second listing can legitimately
            # repeat rows from the first, and comparing against everything seen
            # so far truncated one Senate walk at page 1.
            if urls and urls == previous:
                break
            previous = urls

            for row in rows:
                out.setdefault(row["url"], row)

            dated = [r["date"] for r in rows if r["date"]]
            # Listings run newest-first, so once a whole page predates the
            # cutoff there is nothing older worth paging to. A page with no
            # dates at all must not be allowed to look like an exhausted
            # archive.
            if dated and max(dated) < since.isoformat():
                break

    rows = [
        r for r in out.values() if r["date"] is None or r["date"] >= since.isoformat()
    ]
    return sorted(rows, key=lambda r: r["date"] or "", reverse=True)


def main() -> int:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument("committees", nargs="*", help="names to crawl (default: --all)")
    ap.add_argument("--all", action="store_true")
    ap.add_argument("--list", action="store_true", help="show registered committees")
    ap.add_argument("--since", default="2025-01-01")
    ap.add_argument("-o", "--out", default="house_hearings.json")
    args = ap.parse_args()

    if args.list:
        for name, site in sorted(SITES.items()):
            print(f"  {name:20} {site['family']:6} {site['listing']}")
        print("\n  energycommerce       api    use crawl_energycommerce.py")
        return 0

    names = sorted(SITES) if args.all or not args.committees else args.committees
    unknown = [n for n in names if n not in SITES]
    if unknown:
        print(f"unknown: {', '.join(unknown)}", file=sys.stderr)
        return 2

    since = date.fromisoformat(args.since)
    session = requests.Session()
    session.headers["User-Agent"] = UA

    everything: dict[str, list[dict]] = {}
    for name in names:
        rows = crawl_committee(name, session, since)
        everything[name] = rows
        dated = sum(1 for r in rows if r["date"])
        print(
            f"  {name:20} {len(rows):>4} hearings  "
            f"{dated:>4} dated  "
            f"{(rows[0]['date'] if rows and rows[0]['date'] else '-')}"
            f" .. {(rows[-1]['date'] if rows and rows[-1]['date'] else '-')}",
            file=sys.stderr,
        )

    with open(args.out, "w") as fh:
        json.dump(everything, fh, indent=1)
        fh.write("\n")

    csv_path = args.out.rsplit(".", 1)[0] + ".csv"
    with open(csv_path, "w", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(["committee", "date", "title", "url"])
        for name, rows in everything.items():
            for r in rows:
                writer.writerow([name, r["date"] or "", r["title"] or "", r["url"]])

    total = sum(len(v) for v in everything.values())
    undated = sum(1 for v in everything.values() for r in v if not r["date"])
    print(
        f"\n{total} hearings across {len(everything)} committees "
        f"({undated} undated) -> {args.out}, {csv_path}",
        file=sys.stderr,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
