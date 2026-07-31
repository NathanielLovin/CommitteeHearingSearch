"""Enumerate a Senate committee's hearings from its meetings listing.

Committee sites run different themes, so both paging and row markup vary. Each
committee is registered in SITES with the name of a pagination style and a row
parser; the styles and parsers live in their own registries so adding a
committee is a config entry, not new crawl logic.

Three committees (hsgac, indian, intelligence) render their listing
client-side, so there is no page-2 URL to fetch. They are registered with
`source: "rest"` and crawled through the WordPress REST API instead. See
probe_listings.py for how that was established.

Usage:
    python crawl_hearings.py commerce -o commerce_hearings.json
    python crawl_hearings.py --list
"""

import argparse
import datetime as dt
import html as html_mod
import json
import re
import urllib.parse as up

import requests
from bs4 import BeautifulSoup

UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0 Safari/537.36"
)


def log(message):
    """Progress output. Reassigned to tqdm.write by scrape_hearings.py so the
    crawl's own logging doesn't tear through an active progress bar."""
    print(message)


MONTHS = {
    m: i
    for i, m in enumerate(
        "jan feb mar apr may jun jul aug sep oct nov dec".split(), start=1
    )
}
# Date shapes seen across the themes, tried in this order.
# Trailing `(?!\d)` rather than `\b`: these values arrive as
# "2026-07-21T02:30", and `\b` cannot match between "1" and "T".
ISO_RE = re.compile(r"(?<!\d)(20\d\d)-(\d{2})-(\d{2})(?!\d)")
SLASH_RE = re.compile(r"\b(\d{1,2})[./](\d{1,2})[./](\d{2}(?:\d\d)?)\b")
LONG_RE = re.compile(r"\b([A-Z][a-z]{2})[a-z]* (\d{1,2}),? (20\d\d)\b")
# Trailing -MM-DD-YYYY on a detail-page slug (agriculture, rules), the only
# date available on rows the theme renders without a <time> element.
SLUG_DATE_RE = re.compile(r"-(\d{2})-(\d{2})-(20\d\d)(?:/|$)")
# Year and month from a detail-page path: /hearings/2026/7/slug (energy) or
# /2026/7/slug (veterans). Those themes print only "Jul 22" in the row.
PATH_YM_RE = re.compile(r"/(20\d\d)/(\d{1,2})/")
# "Jul 22" / "Jul 22, 2026"
MON_DAY_RE = re.compile(r"\b([A-Z][a-z]{2})[a-z]* (\d{1,2})\b")
# Clock time, which most themes fold into the same cell as the date
# ("Date: 06/10/26 Time: 10:00am", "08/04/26 at 10:15am", "Jul 22 4:00 pm").
CLOCK_RE = re.compile(r"\b(\d{1,2}:\d{2})\s*([APap]\.?[Mm]\.?)?")


def clock_time(text):
    """Clock time out of a cell that may also hold the date."""
    m = CLOCK_RE.search(text or "")
    if not m:
        return None
    return f"{m.group(1)}{(' ' + m.group(2)) if m.group(2) else ''}".strip()


def iso_date(text, url=None):
    """Best-effort YYYY-MM-DD from a listing cell, falling back to the URL.

    Themes disagree on format and several omit the year from the row entirely,
    so this tries every shape seen in the survey rather than assuming one.
    """
    text = text or ""

    m = SLASH_RE.search(text)
    if m:
        mo, day, yr = m.groups()
        yr = yr if len(yr) == 4 else f"20{yr}"
        return f"{yr}-{int(mo):02d}-{int(day):02d}"

    m = ISO_RE.search(text)
    if m:
        return "-".join(m.groups())

    m = LONG_RE.search(text)
    if m:
        mon, day, yr = m.groups()
        if mon.lower() in MONTHS:
            return f"{yr}-{MONTHS[mon.lower()]:02d}-{int(day):02d}"

    if url:
        # "Jul 22" in the row + the year from the URL path.
        ym = PATH_YM_RE.search(url)
        md = MON_DAY_RE.search(text)
        if ym and md:
            mon, day = md.groups()
            if mon.lower() in MONTHS:
                return f"{ym.group(1)}-{MONTHS[mon.lower()]:02d}-{int(day):02d}"
        m = SLUG_DATE_RE.search(url)
        if m:
            mo, day, yr = m.groups()
            return f"{yr}-{mo}-{day}"
        if ym:
            return None
    return None


def clean(el, drop=("sr-only", "bold")):
    """Cell text with the theme's visually-hidden field labels removed.

    Several themes prefix each cell with a `<span class="sr-only">Date:</span>`
    style label, which would otherwise land in the extracted value.
    """
    if el is None:
        return None
    el = BeautifulSoup(str(el), "html.parser")
    for cls in drop:
        for span in el.select(f".{cls}"):
            span.decompose()
    text = el.get_text(" ", strip=True)
    text = re.sub(r"\s+", " ", text)
    return text or None


def text_of(row, *selectors):
    """First non-empty match among several candidate selectors."""
    for sel in selectors:
        got = clean(row.select_one(sel))
        if got:
            return got
    return None


# --- pagination styles -------------------------------------------------------
# Each takes (listing_url, page_number) and returns the URL to fetch. Page 1 is
# the bare listing URL, since some themes 404 or reset on an explicit page=1.

def page_mt_page(listing_url, page):
    return listing_url if page == 1 else f"{listing_url}?mt_page={page}"


def page_query(listing_url, page):
    return listing_url if page == 1 else f"{listing_url}?page={page}"


def page_pagenum_rs(listing_url, page):
    return listing_url if page == 1 else f"{listing_url}?PageNum_rs={page}"


def page_path(listing_url, page):
    return listing_url if page == 1 else f"{listing_url}/{page}"


def page_single(listing_url, page):
    """Listing that shows everything on one page."""
    return listing_url if page == 1 else None


PAGINATION = {
    "mt_page": page_mt_page,
    "query_page": page_query,
    "PageNum_rs": page_pagenum_rs,
    "path": page_path,
    "single": page_single,
}


# --- row parsers -------------------------------------------------------------
# Each takes (html, page_url) and returns a list of meeting dicts with the keys
# url / title / date / date_raw / time / location / type.

def record(page_url, href, title, date_raw, time=None, location=None, type_=None):
    url = up.urljoin(page_url, href)
    return {
        "url": url,
        "title": title,
        # Most themes give no dedicated time cell, folding the clock into the
        # date cell instead, so fall back to digging it out of there. Run the
        # dedicated cell through the same extractor to shed decoration like
        # commerce's "at 10:00am".
        "time": clock_time(time) or clock_time(date_raw),
        "date": iso_date(date_raw, url),
        "date_raw": date_raw,
        "location": location,
        "type": type_,
    }


def parse_capigacr(html, page_url):
    """Rows from the 'capigacr' meetings table (commerce)."""
    soup = BeautifulSoup(html, "html.parser")

    def cell(row, suffix):
        return clean(row.select_one(f".capigacr-meetings-table{suffix}"))

    out = []
    for row in soup.select(".capigacr-meetings-table__row"):
        if "capigacr-meetings-table__row--header" in (row.get("class") or []):
            continue
        link = row.find("a", href=True)
        if not link:
            continue
        out.append(
            record(
                page_url,
                link["href"],
                cell(row, "__title"),
                cell(row, "__date-part"),
                cell(row, "__time-part"),
                cell(row, "__location"),
                cell(row, "__taxonomy"),
            )
        )
    return out


def parse_legislationlist(html, page_url):
    """Rows from the 'LegislationList' theme.

    Seven committees share this theme in four different dialects: semantic
    `__titleCol`/`__dateCol` classes (agriculture, armed-services, help,
    rules), `__colType`/`__colDate` wrappers (judiciary), and bare Bootstrap
    columns with no semantic classes at all (aging, foreign). The item itself
    is sometimes the `<a>` rather than containing one. So each field is looked
    up by whichever selector hits, with a positional-column fallback.
    """
    soup = BeautifulSoup(html, "html.parser")
    out = []
    for row in soup.select(".LegislationList__item"):
        if row.name == "a" and row.get("href"):
            href = row["href"]
        else:
            link = row.select_one(
                ".LegislationList__title, .LegislationList__link, a[href]"
            )
            href = link.get("href") if link else None
        if not href:
            continue

        title = text_of(
            row, ".LegislationList__title", ".LegislationList__link", "a[href]"
        )
        type_ = text_of(
            row, ".LegislationList__typeCol", ".LegislationList__colType"
        )
        location = text_of(
            row, ".LegislationList__locationCol", ".LegislationList__colLocation"
        )
        # aging and foreign label nothing; fall back to column order
        # (title, type, location, date).
        if type_ is None or location is None:
            cols = [c for c in row.select(".row > *")]
            if len(cols) >= 4:
                type_ = type_ or clean(cols[1])
                location = location or clean(cols[2])

        time_el = row.find("time")
        # Prefer the row's own MM/DD/YY text over a `datetime` attribute:
        # judiciary's attribute is UTC (14:15:00Z for a 10:15am ET hearing),
        # which can name the wrong local day.
        date_raw = clean(time_el) or (time_el.get("datetime") if time_el else None)
        out.append(record(page_url, href, title, date_raw, None, location, type_))
    return out


def parse_vevent(html, page_url):
    """Rows from the hCalendar `tr.vevent` tables (appropriations, banking,
    budget, finance).

    These tables also carry `tr.divider` heading rows ("119th Congress",
    "Upcoming Hearings"), which is why a plain `table tbody tr` selector
    overcounted in the survey.
    """
    soup = BeautifulSoup(html, "html.parser")
    out = []
    for row in soup.select("tr.vevent"):
        link = row.select_one("a.url.summary") or row.select_one("a[href]")
        if not link or not link.get("href"):
            continue
        # Appropriations nests the hearing type inside the title link, as
        # "Full Committee Hearing:". `clean` already drops that span, so the
        # title needs no further trimming — slicing it off again ate the first
        # 22 characters of the real title.
        type_ = clean(row.select_one("span.type"))
        title = clean(link, drop=("sr-only", "bold", "type"))
        if type_:
            type_ = type_.rstrip(":").strip() or None

        time_el = row.select_one("time.dtstart") or row.find("time")
        attr = time_el.get("datetime") if time_el else None
        text = clean(time_el)
        # Prefer the date from the attribute (unambiguous) and the clock from
        # the text (which carries the meridiem). Past finance and budget rows
        # print only the date, so fall back to the attribute's clock — but note
        # it is 12-hour with the meridiem dropped, so an 02:00 there is 2:00PM.
        # `date_raw` keeps the original either way.
        date_raw = attr or text
        clock = clock_time(text)
        if not clock and attr and "T" in attr:
            clock = attr.split("T", 1)[1][:5] or None
        out.append(
            record(
                page_url,
                link["href"],
                title,
                date_raw,
                clock,
                clean(row.select_one("span.location")),
                type_,
            )
        )
    return out


def parse_recordlist(html, page_url):
    """Rows from the legacy ColdFusion `table.recordList` (epw, sbc).

    Column order differs between the two — epw runs title/type/location/date,
    sbc runs date/time/title — so cells are picked by class, never position.
    epw also reuses `recordListType` for both the type and location cells, so
    location is identified by its inner `span.location`.
    """
    soup = BeautifulSoup(html, "html.parser")
    out = []
    for row in soup.select("table.recordList tbody tr, table.recordList tr"):
        link = row.select_one("td.recordListTitle a.ContentGrid")
        if not link or not link.get("href"):
            continue
        location = clean(row.select_one("span.location"))
        type_ = None
        for td in row.select("td.recordListType"):
            if not td.select_one("span.location"):
                type_ = clean(td)
                break
        out.append(
            record(
                page_url,
                link["href"],
                clean(link),
                clean(row.select_one("td.recordListDate")),
                clean(row.select_one("td.recordListTime")),
                location,
                type_,
            )
        )
    return out


def parse_jec(html, page_url):
    """Rows from the JEC hearings calendar."""
    soup = BeautifulSoup(html, "html.parser")
    out = []
    for row in soup.select("div.hearing-page-item"):
        link = row.select_one("a.title")
        if not link or not link.get("href"):
            continue
        month_day = clean(row.select_one("span.date__month-day"))
        year = clean(row.select_one("span.date__year"))
        out.append(
            record(
                page_url,
                link["href"],
                clean(link),
                " ".join(p for p in (month_day, year) if p),
                clean(row.select_one("span.date__time")),
                clean(row.select_one("div.hearing-loc")),
                None,
            )
        )
    return out


def element_list(row_sel, date_sel, title_sel, time_sel=None):
    """Build a parser for the block-list theme shared by energy and veterans.

    Same markup, different class prefixes (`element-*` vs `hearing-list-*`).
    Neither prints a year — rows say just "Jul 22" — so `iso_date` recovers it
    from the detail-page path (/hearings/2026/7/slug, /2026/7/slug).
    """

    def parse(html, page_url):
        soup = BeautifulSoup(html, "html.parser")
        out = []
        for row in soup.select(row_sel):
            link = row.find("a", href=True) or row
            href = link.get("href")
            if not href:
                continue
            out.append(
                record(
                    page_url,
                    href,
                    clean(row.select_one(title_sel)),
                    clean(row.select_one(date_sel)),
                    clean(row.select_one(time_sel)) if time_sel else None,
                )
            )
        return out

    return parse


ROW_PARSERS = {
    "capigacr": parse_capigacr,
    "legislationlist": parse_legislationlist,
    "vevent": parse_vevent,
    "recordlist": parse_recordlist,
    "jec": parse_jec,
    "element-list": element_list(
        "div.posttype-list div.element",
        "span.element-date",
        "div.element-title",
        "span.element-time",
    ),
    "hearing-list": element_list(
        "div.hearing-list-item",
        "span.hearing-list-datetime",
        "div.hearing-list-title",
    ),
}


# --- committee registry ------------------------------------------------------
# Keys match the ISVP committee codes used by download_captions.py where the
# two overlap; `host` records the hostname when it differs. pagination/rows are
# style names from the registries above. Every entry below was confirmed by
# probe_listings.py.

SITES = {
    # --- capigacr / mt_page ---
    "commerce": {
        "listing": "https://www.commerce.senate.gov/hearings",
        "pagination": "mt_page",
        "rows": "capigacr",
    },
    # --- LegislationList / PageNum_rs ---
    "agriculture": {
        "listing": "https://www.agriculture.senate.gov/hearings",
        "pagination": "PageNum_rs",
        "rows": "legislationlist",
    },
    "aging": {
        "listing": "https://www.aging.senate.gov/hearings",
        "pagination": "PageNum_rs",
        "rows": "legislationlist",
    },
    "armed-services": {
        "listing": "https://www.armed-services.senate.gov/hearings",
        "pagination": "PageNum_rs",
        "rows": "legislationlist",
    },
    "foreign": {
        "listing": "https://www.foreign.senate.gov/hearings",
        "pagination": "PageNum_rs",
        "rows": "legislationlist",
    },
    "help": {
        "listing": "https://www.help.senate.gov/hearings",
        "pagination": "PageNum_rs",
        "rows": "legislationlist",
    },
    "judiciary": {
        "listing": "https://www.judiciary.senate.gov/committee-activity/hearings",
        "pagination": "PageNum_rs",
        "rows": "legislationlist",
    },
    "rules": {
        "listing": "https://www.rules.senate.gov/hearings/list",
        "pagination": "PageNum_rs",
        "rows": "legislationlist",
    },
    # --- hCalendar vevent / PageNum_rs ---
    "approps": {
        "host": "appropriations",
        "listing": "https://www.appropriations.senate.gov/hearings",
        "pagination": "PageNum_rs",
        "rows": "vevent",
    },
    "banking": {
        "listing": "https://www.banking.senate.gov/hearings",
        "pagination": "PageNum_rs",
        "rows": "vevent",
    },
    "budget": {
        "listing": "https://www.budget.senate.gov/hearings",
        "pagination": "PageNum_rs",
        "rows": "vevent",
    },
    "finance": {
        "listing": "https://www.finance.senate.gov/hearings",
        "pagination": "PageNum_rs",
        "rows": "vevent",
    },
    # --- legacy ColdFusion recordList / ?page= ---
    "epw": {
        "listing": "https://www.epw.senate.gov/public/index.cfm/hearings",
        "pagination": "query_page",
        "rows": "recordlist",
        # Business meetings live on a second listing of the same theme.
        "extra_listings": [
            "https://www.epw.senate.gov/public/index.cfm/business-meetings"
        ],
    },
    "sbc": {
        "host": "smbiz",
        "listing": "https://www.sbc.senate.gov/public/index.cfm/hearings",
        "pagination": "query_page",
        "rows": "recordlist",
    },
    "jec": {
        "listing": "https://www.jec.senate.gov/public/index.cfm/hearings-calendar",
        "pagination": "query_page",
        "rows": "jec",
    },
    # --- block-list theme / ?page= ---
    "energy": {
        "listing": "https://www.energy.senate.gov/hearings",
        "pagination": "query_page",
        "rows": "element-list",
        "extra_listings": ["https://www.energy.senate.gov/business-meetings"],
    },
    "veterans": {
        "host": "vetaff",
        "listing": "https://www.veterans.senate.gov/hearings",
        "pagination": "query_page",
        "rows": "hearing-list",
    },
    # --- REST API: listing is rendered client-side, so there is no page 2 ---
    "hsgac": {
        "source": "rest",
        "home": "https://www.hsgac.senate.gov",
        # Full committee plus 14 subcommittee post types. The /hearings/ page
        # shows only the first, so scraping it would drop ~700 hearings.
        "types": r"^hearings",
    },
    "indian": {
        "source": "rest",
        "home": "https://www.indian.senate.gov",
        "types": r"^hearings$",
    },
    "intelligence": {
        "source": "rest",
        "home": "https://www.intelligence.senate.gov",
        # Hearings are ordinary posts, not a custom type. 38 = open-hearings;
        # 39 = closed-hearings has no video, so it is excluded by default.
        "categories": [38],
    },
}


def crawl(site, session, max_pages=500, since=None):
    """Page through a listing, newest-first, collecting meeting records.

    `since` (ISO date) filters rows and stops paging once a whole page predates
    it, so a full-archive walk isn't needed to get one Congress.
    """
    next_url = PAGINATION[site["pagination"]]
    parse = ROW_PARSERS[site["rows"]]
    listings = [site["listing"]] + list(site.get("extra_listings", []))

    records = {}
    for listing in listings:
        listing = listing.rstrip("/")
        if len(listings) > 1:
            log(f"-- {listing}")
        previous = None
        for page in range(1, max_pages + 1):
            url = next_url(listing, page)
            if url is None:
                break
            resp = session.get(url, timeout=30)
            resp.raise_for_status()
            rows = parse(resp.text, resp.url)
            if not rows:
                log(f"page {page}: empty, stopping")
                break

            # Some themes clamp an out-of-range page to the last page instead
            # of returning nothing. Compare against the previous page only:
            # "every row already seen" is not enough on its own, because a
            # second listing can legitimately repeat rows from the first
            # (epw files its business meetings under /hearings too).
            seen = {r["url"] for r in rows}
            if seen == previous:
                log(f"page {page}: identical to previous page, stopping")
                break
            previous = seen

            if since:
                dated = [r for r in rows if r["date"]]
                # Keep rows the theme rendered without any date rather than
                # dropping them; a dateless page must not look like an
                # exhausted archive and cut the walk short.
                kept = [r for r in rows if not r["date"] or r["date"] >= since]
                if dated and not any(r["date"] >= since for r in dated):
                    log(f"page {page}: all dated rows before {since}, stopping")
                    break
                rows = kept

            fresh = [r for r in rows if r["url"] not in records]
            log(f"page {page}: {len(rows)} rows, {len(fresh)} new")
            for r in rows:
                records.setdefault(r["url"], r)
        else:
            log(f"warning: hit max_pages={max_pages}; listing may be truncated")
    return list(records.values())


def rest_endpoints(site, session):
    """REST paths to walk for a `source: rest` committee."""
    if site.get("categories"):
        return [f"/wp-json/wp/v2/posts?categories={c}" for c in site["categories"]]
    resp = session.get(f"{site['home']}/wp-json/wp/v2/types", timeout=30)
    resp.raise_for_status()
    pattern = re.compile(site["types"])
    return [
        f"/wp-json/wp/v2/{meta['rest_base']}"
        for name, meta in resp.json().items()
        if pattern.search(name)
    ]


def strip_html(value):
    if not value:
        return None
    text = BeautifulSoup(html_mod.unescape(value), "html.parser").get_text(" ", strip=True)
    return re.sub(r"\s+", " ", text).strip() or None


# WP's own `date` field is when the post was *published*, which is typically a
# week or so before the hearing it announces (a 2026-07-29 post for an
# 2026-08-05 meeting). The real hearing time lives in an ACF field, under a
# different key per site.
ACF_DATE_KEYS = ("hearing_date_time", "date_time")
# `after=` filters on the publish date, so the window has to be widened before
# filtering on the hearing date client-side.
PUBLISH_LEAD_DAYS = 180


def rest_record(item):
    """One meeting from a WP REST item, dated by ACF rather than publish date."""
    acf = item.get("acf") or {}
    raw = next((acf.get(k) for k in ACF_DATE_KEYS if acf.get(k)), None)
    date = iso_date(raw) if raw else None

    type_ = acf.get("committee_type")
    if isinstance(type_, list):
        type_ = ", ".join(str(t) for t in type_) or None
    # Fall back to the post type, which is what keeps hsgac's subcommittee
    # hearings distinguishable from full-committee ones.
    rec = {
        "url": item["link"],
        "title": strip_html((item.get("title") or {}).get("rendered")),
        "date": date,
        "date_raw": raw,
        "time": clock_time(raw),
        "location": acf.get("location") or None,
        "type": type_ or item.get("type"),
        "post_type": item.get("type"),
        "published": (item.get("date") or "")[:10] or None,
    }
    # intelligence publishes the ISVP filename component directly, which is
    # exactly what download_captions.py needs to build the HLS URL.
    if acf.get("hearing_video_key"):
        rec["video_key"] = acf["hearing_video_key"]
    return rec


def crawl_rest(site, session, max_pages=500, since=None):
    """Collect records from the WP REST API, newest-first by publish date."""
    after = None
    if since:
        after = (
            dt.date.fromisoformat(since) - dt.timedelta(days=PUBLISH_LEAD_DAYS)
        ).isoformat()

    records = {}
    for endpoint in rest_endpoints(site, session):
        log(f"-- {endpoint}")
        join = "&" if "?" in endpoint else "?"
        for page in range(1, max_pages + 1):
            url = (
                f"{site['home']}{endpoint}{join}per_page=100&page={page}"
                "&orderby=date&order=desc"
            )
            if after:
                url += f"&after={after}T00:00:00"
            resp = session.get(url, timeout=30)
            if resp.status_code == 400:
                # WP returns 400 for a page past the last one.
                break
            resp.raise_for_status()
            items = resp.json()
            if not items:
                break
            kept = 0
            for it in items:
                rec = rest_record(it)
                # Filter on the hearing date, not the publish date.
                if since and rec["date"] and rec["date"] < since:
                    continue
                records.setdefault(rec["url"], rec)
                kept += 1
            total = resp.headers.get("X-WP-TotalPages")
            log(f"page {page}: {len(items)} items, {kept} kept (of {total} pages)")
            if total and page >= int(total):
                break
        else:
            log(f"warning: hit max_pages={max_pages}")
    return list(records.values())


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("committee", nargs="?", help="committee key, e.g. commerce")
    ap.add_argument("--list", action="store_true", help="show registered committees")
    ap.add_argument("-o", "--out")
    ap.add_argument("--max-pages", type=int, default=500)
    ap.add_argument(
        "--since",
        default="2025-01-01",
        help="ISO date; stop once a page predates it (default: 119th Congress)",
    )
    args = ap.parse_args()

    if args.list or not args.committee:
        log("registered committees:")
        for key, cfg in sorted(SITES.items()):
            if cfg.get("source") == "rest":
                log(f"  {key:15} {'rest':11} {'-':15} {cfg['home']}")
            else:
                log(
                    f"  {key:15} {cfg['pagination']:11} {cfg['rows']:15} "
                    f"{cfg['listing']}"
                )
        log(f"\npagination styles: {', '.join(sorted(PAGINATION))}")
        log(f"row parsers:       {', '.join(sorted(ROW_PARSERS))}")
        log("\nethics is intentionally absent: it holds no public hearings.")
        return

    if args.committee not in SITES:
        raise SystemExit(
            f"unknown committee {args.committee!r}; "
            f"registered: {', '.join(sorted(SITES))}"
        )
    if not args.out:
        raise SystemExit("-o/--out is required")

    session = requests.Session()
    session.headers["User-Agent"] = UA

    site = SITES[args.committee]
    runner = crawl_rest if site.get("source") == "rest" else crawl
    records = runner(site, session, args.max_pages, args.since)
    records.sort(key=lambda r: r["date"] or "", reverse=True)

    with open(args.out, "w", encoding="utf-8") as fh:
        json.dump(records, fh, indent=2)

    dated = [r for r in records if r["date"]]
    kinds = {}
    for r in records:
        kinds[r["type"]] = kinds.get(r["type"], 0) + 1
    print(f"\n{len(records)} meetings -> {args.out}")
    if dated:
        span = f"{min(r['date'] for r in dated)} .. {max(r['date'] for r in dated)}"
        log(f"date range: {span}")
    if len(dated) != len(records):
        log(f"warning: {len(records) - len(dated)} rows have no parseable date")
    print(
        "types:",
        ", ".join(f"{k}={v}" for k, v in sorted(kinds.items(), key=lambda x: -x[1])),
    )


if __name__ == "__main__":
    main()
