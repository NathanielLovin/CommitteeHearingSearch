"""Probe each Senate committee's hearings listing to work out how to crawl it.

Reads the committee list off senate.gov, finds each committee's hearings page,
and reports which row markup it uses and which pagination style actually
advances the listing. Output feeds the SITES registry in crawl_hearings.py.

Three committees serve their listing only through an AJAX widget, so there is
no page-2 URL to find; for those the WordPress REST API is the crawl path and
this script probes that instead (see REST_SOURCES). Ethics publishes no hearings
listing at all.

Usage:
    python probe_listings.py [-o probe.json]
"""

import argparse
import json
import re
import urllib.parse as up

import requests
from bs4 import BeautifulSoup

INDEX = "https://www.senate.gov/committees/index.htm"
UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0 Safari/537.36"
)
# Pagination candidates, tried in order; the first that yields different rows
# than page 1 wins.
CANDIDATES = [
    ("mt_page", "{u}?mt_page=2"),
    ("query_page", "{u}?page=2"),
    ("PageNum_rs", "{u}?PageNum_rs=2"),
    ("path", "{u}/2"),
    ("paged", "{u}?paged=2"),
]
# Row-markup signatures to test for, in priority order. Specific themes first:
# `table-tr` and `article` are fallbacks broad enough to match a site whose
# real row markup is one of the named ones.
SIGNATURES = [
    ("capigacr", ".capigacr-meetings-table__row"),
    ("legislationlist", ".LegislationList__item"),
    ("recordlist", "table.recordList tbody tr"),
    ("hearing-list", "div.hearing-list-item"),
    ("element-list", "div.posttype-list div.element"),
    ("jec", "div.hearing-page-item"),
    # hCalendar rows. Must precede the loose `table-tr` fallback: these tables
    # also carry `tr.divider` heading rows, which inflated the survey's counts
    # (banking 38 rows for 14 hearings) and made budget/finance look like they
    # shared links across pages.
    ("vevent", "tr.vevent"),
    ("views-row", ".views-row"),
    ("table-tr", "table tbody tr"),
    ("article", "article"),
]
# Listing paths to try, in order. The `/public/index.cfm/` forms are the legacy
# ColdFusion sites (epw, sbc, jec, ethics); everything else is one CMS or
# another sitting at a bare path.
ALT_PATHS = [
    "/hearings",
    "/hearings-and-business-meetings",
    "/hearings-meetings",
    "/committee-activity/hearings",
    "/legislation-and-hearings",
    "/events",
    "/public/index.cfm/hearings",
    "/public/index.cfm/hearings-calendar",
    "/category/hearings/",
]
# Detail-page URL families seen across the 21 sites:
#   /hearings/some-slug                     (commerce, hsgac, indian, ...)
#   /hearings/2025/10/some-slug             (energy)
#   /2026/7/some-slug                       (veterans)
#   ...index.cfm/hearings?ID=<GUID>         (epw, sbc, jec)
LINK_RE = re.compile(
    r"(/(?:hearings?|meetings?)/[a-z0-9][a-z0-9-]{12,}"
    r"|/20\d\d/\d\d?/[a-z0-9-]{12,}"
    r"|[?&]ID=[0-9A-F]{8}-[0-9A-F]{4})",
    re.I,
)
# Committees whose listing is rendered client-side (JetEngine grid on hsgac and
# indian, Divi blog module on intelligence): every ?page= variant returns page 1
# verbatim. All three expose an open WP REST API, which is a better source
# anyway — dated, paginated, and no markup to parse.
REST_SOURCES = {
    "hsgac": {"types": r"^hearings", "note": "full committee + 14 subcommittee types"},
    "indian": {"types": r"^hearings$", "note": None},
    # Divi site: hearings are ordinary posts in category 37 ('hearings'),
    # with 38=open-hearings and 39=closed-hearings beneath it. Only open
    # hearings carry video, so 38 is the set worth captioning.
    "intelligence": {
        "posts_categories": [37, 38, 39],
        "note": "posts by category, not a custom type",
    },
}
# Committees with no hearings listing to crawl.
NO_LISTING = {
    "ethics": "Select Committee on Ethics holds no public hearings; "
    "/public/index.cfm/upcoming-events exists but ships no rows.",
}
# Second listings on the same theme, worth crawling alongside the main one.
EXTRA_LISTINGS = {
    "energy": ["/business-meetings"],
    "epw": ["/public/index.cfm/business-meetings"],
}


def committee_sites(session):
    """Pull committee name + homepage from the senate.gov index table."""
    soup = BeautifulSoup(session.get(INDEX, timeout=30).text, "html.parser")
    table = soup.find(id="listOfCommittees")
    out = []
    for tr in table.find_all("tr"):
        cells = tr.find_all(["td", "th"])
        if not cells:
            continue
        link = cells[0].find("a", href=True)
        if not link:
            continue
        host = up.urlparse(link["href"]).netloc
        # Skip the joint committees that just point at senate.gov info pages.
        if not host.endswith(".senate.gov") or host == "www.senate.gov":
            continue
        out.append(
            {
                "name": cells[0].get_text(" ", strip=True),
                "key": host.split(".")[1] if host.startswith("www.") else host.split(".")[0],
                "home": f"https://{host}",
            }
        )
    return out


def hearing_links(soup, page_url):
    """Detail-page links that look like individual hearings."""
    found = []
    for a in soup.find_all("a", href=True):
        if LINK_RE.search(a["href"]):
            # Drop the fragment: epw links each hearing twice, once bare and
            # once as ...?ID=<GUID>#RelatedFiles, which would double the count
            # and defeat the page1-vs-page2 set comparison.
            found.append(up.urljoin(page_url, a["href"]).split("#")[0])
    return sorted(set(found))


def detect_rows(soup):
    """Which row signature best matches, and how many rows it finds."""
    for name, sel in SIGNATURES:
        n = len(soup.select(sel))
        if n >= 3:
            return name, n
    return None, 0


def find_listing(site, session):
    """Try the known listing paths, keeping whichever yields the most links."""
    best = None
    for path in ALT_PATHS:
        url = f"{site['home']}{path}"
        try:
            resp = session.get(url, timeout=30, allow_redirects=True)
        except Exception as exc:
            best = best or (0, url, None, f"{type(exc).__name__}: {exc}")
            continue
        if not resp.ok:
            best = best or (0, url, resp, None)
            continue
        n = len(hearing_links(BeautifulSoup(resp.text, "html.parser"), resp.url))
        if best is None or n > best[0]:
            best = (n, url, resp, None)
        if n:
            break
    return best


def probe_rest(site, session):
    """Confirm the REST endpoints for an AJAX-only listing, with item counts."""
    spec = REST_SOURCES[site["key"]]
    result = dict(site, source="rest", rest={}, note=spec.get("note"))

    if "posts_categories" in spec:
        for cat in spec["posts_categories"]:
            path = f"/wp-json/wp/v2/posts?categories={cat}"
            resp = session.get(f"{site['home']}{path}&per_page=1", timeout=30)
            if resp.ok:
                result["rest"][path] = int(resp.headers.get("X-WP-Total", 0))
        return result

    types = session.get(f"{site['home']}/wp-json/wp/v2/types", timeout=30)
    if not types.ok:
        result["error"] = f"types endpoint returned {types.status_code}"
        return result
    pattern = re.compile(spec["types"])
    for name, meta in types.json().items():
        if not pattern.search(name):
            continue
        path = f"/wp-json/wp/v2/{meta['rest_base']}"
        resp = session.get(f"{site['home']}{path}?per_page=1", timeout=30)
        if resp.ok:
            result["rest"][path] = int(resp.headers.get("X-WP-Total", 0))
    return result


def probe(site, session):
    if site["key"] in NO_LISTING:
        return dict(site, source="none", note=NO_LISTING[site["key"]])
    if site["key"] in REST_SOURCES:
        return probe_rest(site, session)

    found = find_listing(site, session)
    _, listing, resp, error = found
    result = dict(site, source="html", listing=listing)
    if error:
        result["error"] = error
        return result
    if resp is None:
        result["error"] = "no listing found"
        return result

    result["status"] = resp.status_code
    result["final_url"] = resp.url
    if not resp.ok:
        return result

    soup = BeautifulSoup(resp.text, "html.parser")
    result["rows"], result["row_count"] = detect_rows(soup)
    page1 = hearing_links(soup, resp.url)
    result["links"] = len(page1)
    if site["key"] in EXTRA_LISTINGS:
        result["extra_listings"] = EXTRA_LISTINGS[site["key"]]

    if not page1:
        result["pagination"] = None
        return result

    # Paginate from the post-redirect URL: jec's /public/index.cfm/hearings
    # redirects to /hearings-calendar, and ?page=2 on the pre-redirect path
    # just lands back on page 1.
    base = resp.url.split("?")[0].rstrip("/")
    for name, template in CANDIDATES:
        url = template.format(u=base)
        try:
            r2 = session.get(url, timeout=30, allow_redirects=True)
        except Exception:
            continue
        if not r2.ok:
            continue
        page2 = hearing_links(BeautifulSoup(r2.text, "html.parser"), r2.url)
        if page2 and not set(page2) & set(page1):
            result["pagination"] = name
            break
        # Partial overlap still means the page moved, just with shared links.
        if page2 and set(page2) != set(page1):
            result["pagination"] = f"{name}?"
            break
    else:
        result["pagination"] = "single-or-unknown"
    return result


def summarize(r):
    """One line per committee for the console table."""
    if r.get("source") == "rest":
        total = sum(r.get("rest", {}).values())
        detail = f"{len(r.get('rest', {}))} endpoints, {total} items"
        return f"{r['key']:14}{'REST':7}{detail:26}{r.get('error') or ''}"
    if r.get("source") == "none":
        return f"{r['key']:14}{'-':7}{'no listing':26}"
    return (
        f"{r['key']:14}"
        f"{str(r.get('status') or r.get('error', 'ERR'))[:6]:7}"
        f"{str(r.get('rows')):18}"
        f"{r.get('row_count', 0):>4}"
        f"{r.get('links', 0):>4}  {r.get('pagination')}"
    )


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("-o", "--out", default="probe.json")
    args = ap.parse_args()

    session = requests.Session()
    session.headers["User-Agent"] = UA

    sites = committee_sites(session)
    print(f"{len(sites)} committee sites\n")
    print(f"{'key':14}{'status':7}{'rows':18}{'n':>4}{'lnk':>4}  pagination")
    print("-" * 72)

    results = []
    for site in sites:
        r = probe(site, session)
        results.append(r)
        print(summarize(r))

    unresolved = [
        r["key"]
        for r in results
        if r.get("source") == "html"
        and (r.get("error") or not r.get("rows") or not r.get("links"))
    ]
    print(f"\nunresolved: {unresolved or 'none'}")

    with open(args.out, "w", encoding="utf-8") as fh:
        json.dump(results, fh, indent=2)
    print(f"wrote {args.out}")


if __name__ == "__main__":
    main()
