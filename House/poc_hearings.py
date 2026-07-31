"""The six hearings in the transcription proof-of-concept.

Chosen so every combination of (chamber, caption source) is covered, because
each one tests a different claim:

- The two Senate hearings already have human-validated speaker labels derived
  from the ISVP captions (see the "Validated hearings" table in CLAUDE.md), so
  they are a *labeled* evaluation set for diarization and speaker assignment.
- The two House CC1 hearings carry broadcast CEA-608/708 captions, which are a
  real transcript (not ASR) and so give a WER baseline for Whisper.
- The two House ASR-only hearings are the common case: 11 of the 18 sampled
  House hearings have nothing but YouTube auto-captions.

`key` is the stem for every artifact — audio, transcript, and eventual turns.
"""

POC = [
    # ---- Senate: labeled ground truth, audio from ISVP HLS -------------------
    {
        "key": "senate_commerce073026",
        "chamber": "senate",
        "committee": "commerce",
        "source": "isvp",
        "comm": "commerce",
        "filename": "commerce073026",
        "title": "Commerce, 2026-07-30",
        "captions": "isvp_labeled",
        "note": "138 turns / 13 speakers; CHAIR CRUZ vs SEN. CRUZ merge case",
    },
    {
        "key": "senate_finance071626",
        "chamber": "senate",
        "committee": "finance",
        "source": "isvp",
        "comm": "finance",
        "filename": "finance071626",
        "title": "Finance, 2026-07-16 (nomination hearing)",
        "captions": "isvp_labeled",
        "note": "138 turns / 15 speakers; 4 nominees, wrong-chamber SEN. SCALISE label",
    },
    # ---- House with broadcast CC1: WER baseline ------------------------------
    {
        "key": "house_agriculture_20260722",
        "chamber": "house",
        "committee": "agriculture",
        "source": "youtube",
        "video_id": "YTQiQFcv_J4",
        "page": "https://agriculture.house.gov/calendar/EventSingle.aspx?EventID=8190",
        "title": "Agriculture, 2026-07-22, testimony from Chief Tom Schultz (USFS)",
        "captions": "cc1",
        "note": "114 min; English - CC1 + DTVCC1 tracks",
    },
    {
        "key": "house_oversight_20260722",
        "chamber": "house",
        "committee": "oversight",
        "source": "youtube",
        "video_id": "AhAPZKA6IEk",
        "page": "https://oversight.house.gov/hearing/the-future-of-dei-in-law-school-accreditation-and-the-legal-profession/",
        "title": "Oversight, 2026-07-22, DEI in law school accreditation",
        "captions": "cc1",
        "note": "79 min; English - CC1 + DTVCC1 tracks",
    },
    # ---- House ASR-only: the common case ------------------------------------
    {
        "key": "house_judiciary_20260722",
        "chamber": "house",
        "committee": "judiciary",
        "source": "youtube",
        "video_id": "81SlFNbbncU",
        "page": "https://judiciary.house.gov/committee-activity/hearings/false-narratives-surrounding-conditions-delaney-hall-ice-detention-0",
        "title": "Judiciary, 2026-07-22, Delaney Hall ICE detention",
        "captions": "asr_only",
        "note": "105 min",
    },
    {
        "key": "house_veterans_20260713",
        "chamber": "house",
        "committee": "veterans",
        "source": "youtube",
        "video_id": "fzzumzymGoA",
        "page": "https://veterans.house.gov/calendar/EventSingle.aspx?EventID=7939",
        "title": "Veterans' Affairs, 2026-07-13, Tech Modernization oversight",
        "captions": "asr_only",
        "note": "124 min; subcommittee hearing",
    },
]

BY_KEY = {h["key"]: h for h in POC}
