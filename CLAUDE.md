# CommitteeHearingSearch

Building a searchable index of congressional committee hearings, using the
captions published alongside hearing video as the transcript source.

Senate hearing captions are US government works, so there is no licensing
constraint on downloading, storing, or indexing them.

## Current status

Senate caption pipeline works end to end and is validated on 4 hearings across
3 committees. The crawler is finished: all 20 crawlable committees are
registered and enumerate cleanly, 1,069 meetings for the 119th Congress. House
work has not started.

The crawler's job is `date` + `url` + `title`; those are the fields to trust.
`time`, `location`, and `type` are collected opportunistically where a listing
happens to publish them and are absent for several committees.

## Scripts

- `download_captions.py <meeting-url>` — full chain from a hearing page to a
  transcript. Flags: `-o` (.vtt), `--txt` (readable), `--json` (structured
  turns, the one to index), `-j` (parallelism).
- `crawl_hearings.py <committee> -o out.json` — enumerate a committee's
  hearings. `--list` shows what's registered, `--since` bounds by date
  (defaults to 2025-01-01, i.e. the 119th Congress).
- `scrape_hearings.py` — run the crawler over every registered committee and
  write `hearings/<committee>/meetings.{json,csv}` plus a flat
  `hearings/index.csv` (`committee,date,title,url,video_key`) for matching
  hearings to video. Takes committee names to do a subset. One committee's site
  being down is caught and reported at the end rather than losing the rest.
- `chunk_captions.py [target...] -o chunks.jsonl [--csv chunks.csv]` — turn
  transcripts into passages for a ColBERT index: ~180 words/chunk (≈250
  tokens), 40 words of overlap, breaking on speaker turns. Targets are
  committee names, directories, or files; default is every
  `hearings/*/captions`, and `House/turns` must be asked for explicitly since
  it re-transcribes 2 Senate hearings that are already in the caption set.
  `--csv` writes the flat form `modal_ragatouille.py` reads. Outputs are 100M+
  — gitignored, regenerate rather than commit.

  It reads **both transcript schemas**, sniffed per file — Senate captions
  (`turns` with a VTT `start` only) and House WhisperX turns (`chamber`/
  `cluster_mapping` present, float `start`/`end`, `confidence`, roster). Only
  the caption side gets the rolling-echo dedup; running it on WhisperX output
  would eat real repetition. `--clean`/`--no-clean` overrides that per run.
  The roster supplies `speaker_name` and `speaker_role`, so House chunks are
  filterable by witness-vs-member in a way Senate captions are not.

  Metadata joins: `index.csv` on `(committee, caption_name)` for Senate, and
  for House the pipeline manifest by `key` (which yields the detail page) then
  `House/house_hearings.json` + `ec_hearings.json` **by URL** — the WhisperX doc
  carries only a synthesized title and no URL of its own. Joining by
  `(committee, date)` is the fallback and is ambiguous: oversight 2026-07-22
  matches 10 hearings, which is why URL comes first.

  **`video_id` comes from `House/audio/manifest.json` via `House/manifest.py`**,
  not from re-scraping — it is keyed by the same hearing key as `turns/`, and
  `manifest.load()` also covers the POC set and the E&C crawl. Each chunk gets
  `video_source` (`youtube`/`isvp`), `video_id`, and `video_url`, a
  `watch?v=…&t=<start>s` deep link that lands on the passage (WhisperX timings
  are relative to the full video). All 4 ids match `video_source.md`. Senate
  chunks have no id by nature — ISVP streams are built from `comm` +
  `caption_name`, so those two plus `start` are the deep-link inputs there.
- `modal_ragatouille.py` — build the ColBERT index on Modal from `chunks.csv`
  (or `.jsonl`). `modal run modal_ragatouille.py --upload` pushes the local
  chunks into the `CommitteeHearings` volume first, since the file is too big
  to commit; `--limit`/`--chamber`/`--committee` cut a trial subset.
  `split_documents=False` — the chunker already sized the passages, and letting
  ColBERT re-split would break the `chunk_id` ↔ timestamp alignment that makes
  a hit deep-linkable. Also writes `hearings.json` (one row per hearing) to the
  volume for the search API's facets.
- `modal_search.py` — serves that index as a JSON API (`modal serve` for dev,
  `modal deploy` for a URL): `/search` (GET or POST), `/committees`,
  `/hearings`, `/health`. Filters are `committee`, `chamber`, `caption_name`,
  `speaker`, `date_from`, `date_to`. Request shaping lives at module level, not
  inside the Modal function, so it is testable without a container.

  **Metadata filtering is post-hoc.** ColBERT applies `k` before the metadata
  is visible, so a filtered query over-fetches `k * OVERFETCH` and trims;
  `may_have_more` is set when results may exist below that horizon. The one
  exact case is a single-hearing query, where `hearings.json`'s `n_chunks` lets
  the API enumerate `{caption_name}-{i:04d}` ids and pass them as `doc_ids`
  (verified exact for all 734 hearings).
- `probe_listings.py -o probe.json` — the listing survey that produced `SITES`.
  Its job is done; kept for re-surveying if a committee redesigns its site.
  Each record carries a `source` of `html`, `rest`, or `none`.
- `check_iframe.py` — one-off that established bs4 suffices for the iframe.

## Key finding: no Playwright needed

Everything runs on `requests` + BeautifulSoup. This was worth establishing
because the video player itself is JS-driven and looks like it requires a
browser:

- The ISVP iframe **is** in the static HTML of the hearing page.
- The `<video>` element (`bitmovinplayer-video-player`) is **not** — Bitmovin
  creates it at runtime, and its `src` is a useless `blob:` URL.
- But the HLS URL is *constructible*, so the browser is unnecessary:

```
https://www-senate-gov-media-srs.akamaized.net/hls/live/{account_id}/{comm}/{filename}/master.m3u8
```

`comm` and `filename` come from the iframe `src` query string. `account_id` is
per-committee (commerce=2036779, approps=2036802, finance=2036795) — **not**
global. The ISVP player page ships the entire 30-committee table, so
`download_captions.py` scrapes it live rather than hardcoding.

Path key is `comm`, confirmed on 3 committees. The table's 5th column
(`finance_finance`, `srs_*`) is legacy naming and never appears in a working
URL — ignore it.

The master playlist offers one 1280x720 video rendition plus an English
subtitle track. Only the subtitles are fetched.

## Caption quirks (the hard part)

Captions are live ASR in a rolling 3-line window where the bottom line grows
one word at a time. Two dedup passes handle this:

- `collapse_rolling` — replaces a line when the next extends it; ignores lines
  re-shown within a 6-line window. Getting this wrong is easy: a naive
  prefix check against only the *next* line produced 49,603 lines instead of
  ~3,200, because the next line is usually the top of the next window.
- `canonical_speakers` — merges label variants for one person. Real cases hit:
  `SEN.`/`SENATOR` prefix, `CHAIR CRUZ` vs `SEN. CRUZ`, `MRS.`/`MS. BROWNE`,
  and the truncation `SEN. BLUNT` for `SEN. BLUNT ROCHESTER`. Also folds a
  rare one-edit-away typo into a more common spelling (caught `MCMCONNELL`).
  Original caption labels are kept in each turn's `label` field, so any bad
  merge is auditable.

`TITLES` must include military and executive titles. Omitting `SEC.` and `GEN.`
silently misattributed 635 label occurrences of witness testimony to whichever
senator spoke last — witnesses vanished from the output entirely rather than
erroring.

Caption timestamps are stream-relative and include pre-gavel dead air (openings
land around 00:15), which is what you want for deep-linking into video.

### Known limitations

- **Unattributed opening block** in 3 of 4 hearings (683–795 words). The
  captioner starts labeling only after the chair's opening statement.
  Attributing it to the presiding chair would be a reasonable heuristic but is
  a guess, so it is currently left unattributed.
- **Caption role prefixes are unreliable.** Finance shows `SEN. SCALISE:` for
  House Majority Leader Scalise introducing a nominee. Canonicalizing to
  surname makes this harmless.
- **Residual ASR artifacts** remain in the text (`-- 20 24` for "2024",
  self-corrections marked `--`). These are in the source, not introduced by
  the collapse. Cleaning them is a separate normalization pass.
- The surname-prefix and typo merges could in principle combine two genuinely
  similar surnames in one hearing.

## Crawler

`crawl_hearings.py` is registry-driven so adding a committee is config, not new
logic:

```
PAGINATION  = {mt_page, query_page, PageNum_rs, path, single}  # (url, page) -> url
ROW_PARSERS = {capigacr, legislationlist, vevent, recordlist,   # (html, url) -> [rec]
               jec, element-list, hearing-list}
SITES       = {commerce: {listing, pagination, rows, extra_listings?}}
            | {hsgac:    {source: rest, home, types|categories}}
```

`SITES` keys match ISVP `comm` codes so the two scripts join up; where the
hostname differs it is recorded in the entry's `host` field (`sbc`→`smbiz`,
`veterans`→`vetaff`, `approps`→`appropriations`).

Listings run newest-first — verified page-by-page on the four `vevent`
committees, whose date ranges decrease monotonically across pages — so
`--since` stops paging once a page predates the cutoff instead of walking the
whole archive. Pagination terminates on an empty page, and clamped
out-of-range pages are caught by comparing a page's row set against the
*previous* page only. Comparing against everything seen so far was wrong: a
second listing can legitimately repeat rows from the first (epw files its
business meetings under `/hearings` too), which truncated that walk at page 1.

### Results (119th Congress, `--since 2025-01-01`)

1,069 meetings across 20 committees. Zero duplicate URLs, zero missing titles,
7 missing dates.

| n | Committees |
|---|---|
| 100+ | judiciary 157, armed-services 110 |
| 50–99 | commerce 96, foreign 95, approps 81, help 79, finance 54, hsgac 53, energy 52 |
| 20–49 | epw 48, veterans 43, agriculture 39, aging 35, sbc 34, banking 32, indian 24 |
| <20 | budget 14, intelligence 10, jec 8, rules 5 |

Small counts are real, not crawl failures: rules held 5 meetings in the window
(its page 1 reaches back to 2023), and intelligence's 10 is the open-hearing
set — see below. Approps starts 2025-04-29 because its listing is genuinely
sparse through early 2025.

The scrape is checked in under `hearings/`. `index.csv` carries the three fields
that matter for matching — date, title, url — keyed by committee, with
`video_key` where the source publishes it (intelligence only, 10 rows). All
1,068 URLs are unique.

**Watch out for intelligence's stale slugs.** Post 16676 is titled "Open
Hearing: Nomination for the Honorable Walter 'Jay' Clayton III…" but its
permalink is `/2026/06/10/closed-briefing-intelligence-matters-74/` — staff
duplicated a closed-briefing post and retitled it without fixing the slug. The
URL is correct and resolves to the right page (verified), so **match on the
`link` field, never on the slug text.** WP's `guid` (`?p=16676`) is a stable
alternative.

Foreign's count moves between 94 and 95 across runs, since upcoming hearings
appear and shift on page 1 while paging.

**7 rows have no date** (armed-services 3, help 3, foreign 1). The listing
renders a "Details" link in place of the date cell, so the date exists only on
the detail page; foreign's one case has the literal text `POSTPONED` in its
`<time>`. These rows are kept with `date: null` rather than dropped, and a
dateless page is not allowed to look like an exhausted archive and cut the walk
short. Filling them in means fetching each detail page.

`type` is absent for energy, veterans, sbc, jec (52/43/34/8 rows — those
listings publish no taxonomy at all), 26 commerce rows, and 13 budget rows. Do
not rely on it as a filter.

### Listing survey (`probe.json`) — complete

All 21 committee sites are resolved. 17 crawl as HTML, 3 via REST, 1 has
nothing to crawl.

| Row markup | Pagination | Committees |
|---|---|---|
| `legislationlist` | `PageNum_rs` | agriculture, aging, armed-services, foreign, help, judiciary, rules |
| `vevent` | `PageNum_rs` | appropriations, banking, budget, finance |
| `capigacr` | `mt_page` | commerce |
| `recordlist` | `query_page` | epw, sbc |
| `element-list` | `query_page` | energy |
| `hearing-list` | `query_page` | veterans |
| `jec` | `query_page` | jec |

The probe originally called the second group `table-tr` (`table tbody tr`) and
flagged budget and finance as `PageNum_rs?` because page 2 shared links with
page 1. Writing the parser explained both: the real rows are `tr.vevent`
hCalendar entries, and the tables also carry `tr.divider` heading rows ("119th
Congress (2025-2027)", "Upcoming Hearings") that the loose selector counted.
`probe_listings.py` now uses the specific signature. Same for jec, whose
partial overlap was a pinned upcoming hearing.

`recordlist` (`table.recordList tbody tr`) is the legacy ColdFusion theme at
`/public/index.cfm/hearings`. epw and sbc use **different column orders**
(epw: title/type/location/date; sbc: date/time/title), so cells are selected by
class, never position — and epw reuses `recordListType` for both its type and
location cells, so location is found by its inner `span.location`.

`element-list` and `hearing-list` are one theme with different class prefixes
(`element-*` vs `hearing-list-*`), built from a shared factory.

**`legislationlist` is one theme in four dialects** — this is the messiest
parser and the reason it takes selector fallbacks rather than fixed paths:

- semantic `__titleCol`/`__typeCol`/`__dateCol` — agriculture, armed-services,
  help, rules
- `__colType`/`__colLocation`/`__colDate` wrapping a `__itemText` — judiciary
- no semantic classes at all, bare Bootstrap columns — aging, foreign, which
  need a positional fallback (title, type, location, date)
- the item itself is the `<a>` rather than containing one — foreign

Dates in that theme arrive as `06/10/26`, `08/04/26 at 10:15am`,
`Thursday, December 11, 2025`, a `datetime="June 10, 2026"` attribute, a
`datetime="2026-08-04T14:15:00Z"` attribute, or not at all. Several themes also
prefix each cell with a visually-hidden `<span class="sr-only">Date:</span>`
label, which has to be stripped before the value is read.

Two date traps worth keeping:

- **Prefer the row's `MM/DD/YY` text over a `datetime` attribute.** Judiciary's
  attribute is UTC (`14:15:00Z` for a 10:15am ET hearing), so it can name the
  wrong local day.
- **`\b` cannot terminate an ISO date match.** `\b(20\d\d)-(\d{2})-(\d{2})\b`
  silently fails on `2026-07-21T02:30` because `1` and `T` are both word
  characters. That one bug left every `vevent` row dateless, which in turn
  disabled the `--since` early stop and walked all four archives to completion
  (1,011 approps rows instead of 81). `ISO_RE` uses `(?!\d)` now.

Where a row has no date at all, `iso_date` falls back to the URL: a
`-MM-DD-YYYY` slug suffix (agriculture, rules), or the year from a
`/hearings/2026/7/slug` path combined with the row's own "Jul 22" (energy,
veterans print no year anywhere in the row).

**REST, not HTML — 3 committees.** hsgac and indian render the listing through
a JetEngine AJAX grid and intelligence through a Divi blog module; every
`?page=` / `?paged=` / `/page/2/` variant returns page 1 verbatim. All three
expose an open WP REST API, which is a better source anyway — dated, paginated,
`after=` filterable, no markup:

- hsgac: `/wp-json/wp/v2/hearings` (1,584) **plus 14 subcommittee post types**
  (`hearings_invest`, `hearings_ogm`, `hearings_ffm`, …; 2,272 total). The
  `/hearings/` page shows only the full-committee type, so scraping it would
  silently drop ~700 subcommittee hearings. The post type is kept as `type`,
  which is what keeps subcommittee hearings distinguishable.
- indian: `/wp-json/wp/v2/hearings` (626).
- intelligence: hearings are ordinary posts, not a custom type —
  `/wp-json/wp/v2/posts?categories=37` (1,118 all hearings; 38=open-hearings
  230, 39=closed-hearings 888). Closed meetings have no video, so **38 is the
  set worth captioning** — confirmed because category 45 (`hearings-videos`)
  and category 38 both return exactly 10 items for 2025+, i.e. open hearings
  are precisely the ones with video. `SITES` uses `categories: [38]`.

REST was checked on all 21 sites and only exists on these three plus commerce
(which exposes `meeting`/`meeting_file` types). The other 17 return 404 or 503.

**WP's `date` field is the publish date, not the hearing date.** This is the
trap in the REST path: a post dated 2026-07-29 announces an 2026-08-05 meeting,
so using `date` puts every hearing about a week early. The real value is in ACF,
under a different key per site — `acf.hearing_date_time` (hsgac, indian) and
`acf.date_time` (intelligence). `ACF_DATE_KEYS` tries both; the publish date is
still kept as `published`.

That also breaks the `after=` filter, which only knows the publish date. The
crawler widens the window by `PUBLISH_LEAD_DAYS = 180` and then filters on the
hearing date client-side.

ACF carries two more things worth having: `acf.committee_type` is a much better
`type` than the post type name (though on indian it is a list, and multi-type
meetings come through as `"Legislative Hearing, oversight"`), and
**intelligence publishes `acf.hearing_video_key`** — e.g. `"071526"`, which is
exactly the ISVP filename component `download_captions.py` needs to build the
HLS URL. It is carried through as `video_key`.

**Nothing to crawl — ethics.** The Select Committee on Ethics holds no public
hearings. `/public/index.cfm/upcoming-events` returns 200 but ships zero rows.

Detail-page URLs come in four families, all matched by `LINK_RE`:
`/hearings/<slug>`, `/hearings/2025/10/<slug>` (energy), `/2026/7/<slug>`
(veterans), and `?ID=<GUID>` (epw, sbc, jec). epw links each hearing twice,
bare and `#RelatedFiles`, so fragments are stripped before deduping.

Two committees publish business meetings on a second listing of the same theme,
recorded in `EXTRA_LISTINGS`: energy `/business-meetings`, epw
`/public/index.cfm/business-meetings`.

## Next steps

1. Join the crawler to the caption pipeline: feed the 1,069 meeting URLs to
   `download_captions.py` and find out what fraction actually have an ISVP
   stream. Only 3 committees have been through the caption path so far, and
   nothing confirms that a meeting page always carries video — business
   meetings and closed sessions probably don't.
2. Verify the `host` → ISVP `comm` mapping recorded in `SITES` against a real
   download for each committee. `smbiz`/`vetaff`/`appropriations` are noted but
   untested.
3. Resolve the 7 dateless rows from their detail pages, if the date matters more
   than the extra 7 requests.
4. House of Representatives — different CMS *and* a different video system
   (House committees do not use ISVP), so both the crawler and the caption
   pipeline will need new code paths.

## Validated hearings

| Committee | filename | Turns | Speakers | Notes |
|---|---|---|---|---|
| commerce | commerce073026 | 138 | 13 | `CHAIR CRUZ`/`SEN. CRUZ` merge |
| commerce | commerce060226 | 121 | 8 | `SEN. BLUNT` truncation, `SENATOR CANTWELL` |
| approps | appropsA060926 | 90 | 12 | witness titles, `MCMCONNELL` typo |
| finance | finance071626 | 138 | 15 | nomination hearing, 4 nominees, wrong-chamber label |

Coverage so far spans 3 page themes, 2 URL patterns (`/meetings/`,
`/hearings/`), a subcommittee-suffixed filename (`appropsA060926` — so
Appropriations runs multiple hearings per day; don't assume one stream per
committee-day), and a nomination-hearing format.
