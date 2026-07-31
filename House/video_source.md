# Where House hearing video lives

Method: for each of the 19 crawlable listings in `hearing_page.md`, pull the
listing, walk the detail links in listing order, and open the first rows to see
what the page carries. Every URL below was actually fetched (2026-07-31) and the
video reference read out of the static HTML. No Playwright needed for any of it.

## Headline: it's YouTube, not a House equivalent of ISVP

17 of 19 committees put the recording of a completed hearing on the event's own
detail page as a **YouTube video**, in the static HTML. There is no
`.m3u8`, no `.mp4`, no `houselive.gov` link, no JW Player stream, and no
Bitmovin/ISVP anywhere in the sample. That is a different world from the Senate:
the URL doesn't need to be constructed from an account-id table, but the
captions are YouTube's, not the Senate's live-ASR VTT.

## Per-committee results

| Committee | First past hearing opened | Video reference found | How it's embedded |
|---|---|---|---|
| Agriculture | [EventID=8190](https://agriculture.house.gov/calendar/EventSingle.aspx?EventID=8190) — Jul 22 2026, Chief Tom Schultz testimony | `youtube.com/embed/YTQiQFcv_J4` | iframe |
| Appropriations | [Funding Lapses: Analyzing Shutdown Reform](https://appropriations.house.gov/schedule/hearings/hearing-funding-lapses-analyzing-shutdown-reform) — Jul 22 2026 | `youtube.com/embed/01xlahGSbuo` | iframe |
| Armed Services | [EventID=6580](https://armedservices.house.gov/calendar/EventSingle.aspx?EventID=6580) — May 20 2026, Navy FY27 seapower | `youtube.com/embed/E6clPjOCnxc` | iframe |
| Education & Workforce | [EventID=413503](https://edworkforce.house.gov/calendar/eventsingle.aspx?EventID=413503) — "Building an AI-Ready America" | `youtube.com/live/FR63vqNRH9E?feature=share` | **plain `<a>`, no iframe** |
| Financial Services | [EventID=411178](https://financialservices.house.gov/calendar/EventSingle.aspx?EventID=411178) — Jul 21 2026, FHLBank oversight | `youtube.com/embed/oDY-mcwOYe0` | iframe |
| Foreign Affairs | [Charting a New Course](https://foreignaffairs.house.gov/committee-activity/hearings/charting-a-new-course-countering-china-s-dominance-in-global-shipbuilding) — Jul 20 2026 | `youtube.com/embed/0SJQ4HUVABY` | iframe |
| Homeland Security | [Northern Exposure](https://homeland.house.gov/hearing/northern-exposure-assessing-the-evolving-threat-landscape-at-americas-northern-border/) — Jun 30 2026 | `youtube.com/embed/2VazULnBzYQ` | iframe |
| House Administration | [?ID=2641C57C-…](https://cha.house.gov/hearings?ID=2641C57C-11D2-46A3-BA45-F182ADC37560) — Jul 22 2026, Smithsonian oversight | `youtube.com/watch?v=J-Q4fuu7dPc` | **plain `<a>`, no iframe** |
| Intelligence | [/event/1597/](https://intelligence.house.gov/event/1597/) — Jul 14 2026, states on the frontlines | `youtube.com/embed/IsVKe1iwN2U?feature=oembed` | WP oEmbed iframe |
| Judiciary | [False Narratives … Delaney Hall](https://judiciary.house.gov/committee-activity/hearings/false-narratives-surrounding-conditions-delaney-hall-ice-detention-0) — Jul 22 2026 | `youtube.com/embed/81SlFNbbncU` | iframe |
| Natural Resources | [EventID=418920](https://naturalresources.house.gov/calendar/EventSingle.aspx?EventID=418920) — Jul 21 2026, legislative hearing | `youtube.com/embed/M-k47eTDFGA` | iframe |
| Oversight | [Future of DEI in Law School Accreditation](https://oversight.house.gov/hearing/the-future-of-dei-in-law-school-accreditation-and-the-legal-profession/) — Jul 22 2026 | `youtube.com/embed/AhAPZKA6IEk` | iframe |
| Science | [/2026/7/space-and-aeronautics-subcommittee-hearing](https://science.house.gov/2026/7/space-and-aeronautics-subcommittee-hearing) | `youtube.com/embed/FsSGuBPdBKQ` | iframe |
| Select Committee on the CCP | [Protecting American Innovation](https://chinaselectcommittee.house.gov/committee-activity/hearings/protecting-american-innovation-the-federal-research-security-enterprise) — Jul 20 2026 | `youtube.com/live/Qx-K4zz-K88` | **Drupal `/media/oembed?url=…` wrapper** |
| Transportation | [EventID=410200](https://transportation.house.gov/calendar/EventSingle.aspx?EventID=410200) — Jul 15 2026, Reforming FEMA | `youtube.com/embed/KiCA6fRmWM8` | iframe |
| Veterans' Affairs | [EventID=7939](https://veterans.house.gov/calendar/EventSingle.aspx?EventID=7939) — Jul 13 2026, Tech Modernization | `youtube.com/embed/fzzumzymGoA` | iframe |
| Ways and Means | [Growing Business of Sports](https://waysandmeans.house.gov/event/full-committee-hearing-on-the-growing-business-of-sports-reviewing-federal-tax-policy-in-the-multibillion-dollar-industry/) — Jun 30 2026 | `youtube.com/embed/iXcL5vv_3A8` | iframe |
| **Budget** | [The President's FY2027 Budget Request](https://budget.house.gov/hearing/the-presidents-fiscal-year-2027-budget-request) — Apr 15 2026 | **none** — empty `<div class="video-container">`; only the channel link `youtube.com/HouseBudgetGOP` | — |
| **Small Business** | [EventID=407476](https://smallbusiness.house.gov/calendar/EventSingle.aspx?EventID=407476) — Jul 22 2026 | **none** — only the channel link `youtube.com/SmallBizRepublicans` and a nav "Live Stream" → `/live` | — |

## The two committees with no per-hearing video link

- **Small Business** — checked five consecutive past hearings (EventIDs 407476,
  407473, 407421, 407404, 407390). Not one carries a video reference of any
  kind. Video exists, but only on `youtube.com/SmallBizRepublicans`; matching it
  to a hearing means going through the channel's uploads and joining on
  title/date.
- **Budget** — the CMS has the field but recent hearings leave it empty. Of the
  8 pages opened, only two had an embed, both older:
  Mar 26 2026 (`1HzSqGudNEI`) and Jun 25 2025 (`KEvHydjJLg4`), and those use the
  legacy `//www.youtube.com/embed/ID?rel=0&wmode=opaque` form. Assume Budget
  needs the channel-matching fallback too.

Neither of these is a JS-rendering problem — the pages have no video anywhere,
so a browser wouldn't help.

## Four embed shapes to parse, not one

A single `youtube.com/embed/([\w-]{11})` regex gets 15 of 17. The exceptions:

1. **Plain anchor, no iframe** — Education & Workforce
   (`youtube.com/live/<id>?feature=share`) and House Administration
   (`youtube.com/watch?v=<id>`). Match `watch?v=`, `youtu.be/`, and `/live/`
   as well as `/embed/`.
2. **Drupal oEmbed wrapper** — Select Committee on the CCP. The iframe `src` is
   `http://chinaselectcommittee.house.gov/media/oembed?url=<urlencoded YouTube
   URL>&max_width=0&max_height=0&hash=…`. The video ID has to be URL-decoded out
   of the `url` parameter; there is no bare YouTube URL on the page. Its own
   media pages also use `youtube.com/watch?v=` and `youtube.com/live/`
   interchangeably.
3. **WordPress oEmbed** — Intelligence, `?feature=oembed` suffix. Harmless, but
   strip the query before using the ID.
4. **Legacy `//` protocol-relative** — older Budget pages. Not `https://`.

Also note: every committee page links its own **channel** in the header/footer
(`youtube.com/HouseBudgetGOP`, `youtube.com/c/housesciencegop`,
`youtube.com/energyandcommerce`, `youtube.com/HouseAdminGOP`, …). Those are not
hearing videos. Any extractor has to distinguish a video/embed URL from a
channel/handle URL, or every page will falsely appear to have video — this is
what makes the two null results above easy to miss.

## Consequences for the caption pipeline

- **Nothing carries over from the Senate side.** No ISVP iframe, so no
  `account_id` table, no constructed `master.m3u8`, no Senate WebVTT with
  `SEN. CRUZ:` speaker labels. `download_captions.py` does not apply to the
  House at all.
- **Captions come from YouTube instead**, which changes what the transcript
  looks like. YouTube auto-captions carry no speaker labels, so the
  `canonical_speakers` / `TITLES` machinery has no input to work on — speaker
  attribution for House hearings would have to be inferred (diarization, or
  matching against the witness list on the hearing page) rather than parsed. On
  the other hand, YouTube's ASR is not the rolling 3-line window the Senate
  captioner produces, so `collapse_rolling` is unnecessary.
- **A minority of hearings have human-authored captions**; the rest are ASR, and
  some may have neither. Worth measuring across the 19 committees before
  committing to an approach.
- **Timestamps will be video-relative from the start of the upload**, not the
  stream, so the Senate's "openings land around 00:15 of pre-gavel dead air"
  observation doesn't hold. Deep-links become
  `youtube.com/watch?v=<id>&t=<seconds>`.
- **Two committees (Budget, Small Business) need channel-level matching**, plus
  Energy & Commerce, whose listing is still unresolved. Call it 3 of 20 that
  won't come from the event page.

## Not checked

- Energy & Commerce — listing unresolved (see `hearing_page.md`), so no detail
  page to open.
- Rules, Ethics, JCT, and the two CHA joint committees — no hearings listing.
  Rules does publish video at `rules.house.gov/media/videos`.
- Whether the linked YouTube videos actually have caption tracks. That is the
  next thing to measure, and it decides whether this project's House half is
  feasible.
