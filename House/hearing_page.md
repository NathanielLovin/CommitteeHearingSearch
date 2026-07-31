# House committee hearing pages

Source list: <https://www.house.gov/committees> (24 links to house.gov committee
sites, plus JCT and JEC offsite). Every URL below was fetched with a browser
`User-Agent` and confirmed to return 200 with hearing rows in the **static
HTML** unless the notes say otherwise. `www.house.gov` itself returns 403 to
WebFetch but is fine with a UA header via `requests`.

## Crawlable listings

| Committee | Hearing listing | Theme / notes |
|---|---|---|
| Agriculture | `https://agriculture.house.gov/calendar/eventslisting.aspx?EventTypeID=214&Timeframe=All` | aspx. Business Meetings = 213, Listening Sessions = 215 |
| Appropriations | `https://appropriations.house.gov/schedule/hearings` | Drupal. Markups at `/schedule/markups`, business meetings at `/schedule/business-meetings`; also per-subcommittee `/subcommittees/<sub>/hearings-markups` |
| Armed Services | `https://armedservices.house.gov/calendar/?EventTypeID=214` | evo. Markups = 213 |
| Budget | `https://budget.house.gov/hearings` | items at `/hearing/MM/DD/YYYY/<slug>`; markup notices live in the same list |
| Education & Workforce | `https://edworkforce.house.gov/calendar/list.aspx?EventTypeID=189&Year=2026` | aspx (`list.aspx`, not `eventslisting.aspx`). Markups = 190. **`&Year=YYYY` is required** — without it the page is just an index of year links (2010–2026) and no rows. Rows are lowercase `eventsingle.aspx?EventID=N` |
| Financial Services | `https://financialservices.house.gov/Calendar/?EventTypeID=309` | evo. Markups = 311. Full schedule at `/Calendar/Schedule.aspx` |
| Foreign Affairs | `https://foreignaffairs.house.gov/committee-activity/hearings/all` | `/hearings` alone shows upcoming only; `/all` is the archive. Markups at `/committee-activity/markups/all` |
| Homeland Security | `https://homeland.house.gov/hearings/` | WordPress + The Events Calendar (`tribe`). `/hearing` serves the same page; detail pages are `/hearing/<slug>/`. Default view is date-windowed, so a date range has to be supplied |
| House Administration | `https://cha.house.gov/hearings` | listing rows link `?ID=<GUID>`; the homepage's promo links use `?ContentRecord_id=<GUID>` for the same items — parse `ID=`. Markups at `/markups` |
| Intelligence (HPSCI) | `https://intelligence.house.gov/event-category/hearings/` | WordPress. Business meetings `/event-category/meetings/`, bills `/event-category/bills/`. Official schedule is `docs.house.gov/Committee/Committees.aspx?Code=IG00` |
| Judiciary | `https://judiciary.house.gov/committee-activity/hearings` | Markups at `/committee-activity/markups`, combined at `/schedule` |
| Natural Resources | `https://naturalresources.house.gov/calendar/eventslisting.aspx?EventTypeID=512` | aspx. **512 = Hearings, 513 = Markups, 514 = Forum**; per-Congress archive types 104th–113th are separate IDs (175–181, 158, 264, 510) |
| Oversight & Government Reform | `https://oversight.house.gov/hearing` | WordPress; `/hearings` redirects to the same "Hearings Archive". Markups at `/markup/` |
| Science, Space & Technology | `https://science.house.gov/hearings` | listing rows link `/YYYY/M/<slug>` (e.g. `/2026/7/space-and-aeronautics-subcommittee-hearing`), paginated `?page=N` (12+ pages); the `?ContentRecord_id=<GUID>` form appears only in homepage promos. Markups `/markups`, combined `/committee-schedule` |
| Select Committee on the CCP | `https://chinaselectcommittee.house.gov/committee-activity/hearings/all` | same theme as Foreign Affairs |
| Small Business | `https://smallbusiness.house.gov/calendar/eventslisting.aspx?EventTypeID=253` | aspx. **253 = Full Committee Hearings, 254 = Subcommittee Hearings** (both needed), 269 = Markups |
| Transportation & Infrastructure | `https://transportation.house.gov/calendar/?EventTypeID=541` | evo. Markups = 542, Meetings = 543 |
| Veterans' Affairs | `https://veterans.house.gov/calendar/?EventTypeID=565` | evo. Markups = 566, **Virtual Hearings = 569**. Pre-2015 at `/archives/archived-activity.htm` |
| Ways and Means | `https://waysandmeans.house.gov/hearings/` | WordPress; detail pages `/event/<slug>/`. Markups `/markups/` |

## Unresolved / no listing

| Committee | Status |
|---|---|
| Energy and Commerce | **Unresolved.** Calendar is at `https://energycommerce.house.gov/calendars`, but it's a Next.js app whose event rows are fetched client-side — `__NEXT_DATA__` carries only committee/category filter options, no events. `/calendars/hearings` returns 200 but is the same empty shell (the route is a catch-all, so a 200 there means nothing). No `/hearings`, `/events`, `/calendar`, or WP REST path exists. `/api/rss` exists but is press releases only, and its `<link>` values are broken placeholders (`https://example.com/...`). Needs a JS-bundle/API dig or Playwright. |
| Rules | No hearings listing exists. Rules holds *meetings* on special rules; announcements at `https://rules.house.gov/media/announcements` (e.g. `/media/announcement/meeting-announcement-july-20-2026`), bill-level records at `https://rules.house.gov/legislation`, video at `/media/videos`. |
| Ethics | No hearings. `https://ethics.house.gov/events/` lists only training sessions; annual `/summary-of-activities/` is the closest thing to a record. Mirrors Senate Ethics, which also has nothing to crawl. |
| Joint Committee on Taxation | No hearings — `https://www.jct.gov/` is a staff/publications office. |
| Joint Committee on Printing | Administered through House Administration (`https://cha.house.gov/joint-committee-on-printing`); no separate hearing listing. |
| Joint Committee on the Library | Same — `https://cha.house.gov/joint-committee-on-library`, no listing. |
| Joint Economic Committee | Senate-hosted: `https://www.jec.senate.gov/public/index.cfm/hearings-calendar`. Already covered by the Senate crawler's `jec` entry. |

## Pattern notes for the crawler

Four listing families cover 19 of the 20 crawlable committees:

1. **aspx `eventslisting.aspx` / `list.aspx`** (agriculture, edworkforce,
   naturalresources, smallbusiness) — rows link to `EventSingle.aspx?EventID=N`,
   paginated with `&Page=N`. Ten rows per page. Row markup is
   `article-item`, split into `events-future` / `events-past` sections.
2. **evo `/calendar/?EventTypeID=N`** (armedservices, financialservices,
   transportation, veterans) — same CMS vendor, newer theme.
3. **`/committee-activity/hearings` Drupal-ish** (foreignaffairs,
   chinaselectcommittee, judiciary, appropriations) — path-based, `/all` for
   the archive.
4. **WordPress** (budget, homeland, intelligence, oversight, waysandmeans) —
   worth checking each for a WP REST endpoint, which was the better source for
   three Senate committees.

Two sites (cha, science) key items by `?ContentRecord_id=<GUID>` rather than a
slug, like the Senate's epw/sbc/jec.

**Hearings and markups are separate event types everywhere.** Every committee
above splits them, and several add more (business meetings, forums, listening
sessions, virtual hearings). Decide up front whether the index covers markups —
if so, each committee needs two or three listing IDs, not one.

None of these `EventTypeID` values are portable between committees: 214 is
Hearings on agriculture and armedservices, but Hearings is 189 on edworkforce,
309 on financialservices, 512 on naturalresources, 253/254 on smallbusiness,
541 on transportation, and 565 on veterans. They must be recorded per site.

Video is a separate problem: House committees do not use ISVP, and several
(veterans, chinaselectcommittee) point at YouTube.
