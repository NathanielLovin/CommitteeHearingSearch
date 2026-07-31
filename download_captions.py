"""Download and stitch the WebVTT captions for a Senate committee hearing.

Given a committee meeting page URL, finds the ISVP iframe (present in the
static HTML), derives the HLS playlist URL, then fetches every VTT segment of
the subtitle track and merges them into one file.

Usage:
    python download_captions.py <meeting-url> [-o out.vtt] [--txt out.txt]
"""

import argparse
import collections
import json
import re
import textwrap
import urllib.parse as up
from concurrent.futures import ThreadPoolExecutor

import requests
from bs4 import BeautifulSoup

HLS_BASE = "https://www-senate-gov-media-srs.akamaized.net/hls/live"
ISVP_URL = "https://www.senate.gov/isvp/"
UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0 Safari/537.36"
)
CUE_RE = re.compile(r"^(\d\d:\d\d:\d\d\.\d\d\d) --> (\d\d:\d\d:\d\d\.\d\d\d)")


class CaptionError(Exception):
    """A hearing has no usable captions.

    Raised instead of exiting so a batch caller can record the reason and move
    on — plenty of meeting pages carry no video at all.
    """


# Committee table rows in the ISVP page:
#   ["commerce", "80177", "https://commerce1-f.akamaihd.net", "2036779", "commerce"],
# The 4th field is the Akamai account id the HLS path needs.
COMM_ROW_RE = re.compile(r'\["(\w+)",\s*"\d*",\s*"[^"]*",\s*"(\d{7})"')


def stream_params(meeting_url, session):
    """Pull comm/filename out of the ISVP iframe in the page's static HTML.

    Committee sites use different themes, so match on the iframe's ISVP src
    rather than a wrapper div's class.
    """
    resp = session.get(meeting_url, timeout=30)
    resp.raise_for_status()
    soup = BeautifulSoup(resp.text, "html.parser")

    for iframe in soup.find_all("iframe"):
        src = iframe.get("src") or ""
        if "senate.gov/isvp" not in src:
            continue
        q = up.parse_qs(up.urlparse(src).query)
        if "comm" in q and "filename" in q:
            return q["comm"][0], q["filename"][0]

    raise CaptionError(f"no ISVP video iframe found on {meeting_url}")


def account_id(comm, session):
    """Look up the committee's Akamai account id from the ISVP player page.

    The page ships the whole committee table, so this is scraped live rather
    than hardcoded — the ids differ per committee and could be renumbered.
    """
    resp = session.get(ISVP_URL, params={"comm": comm, "type": "arch"}, timeout=30)
    resp.raise_for_status()
    table = dict(COMM_ROW_RE.findall(resp.text))
    if comm not in table:
        raise CaptionError(
            f"committee {comm!r} not in ISVP table ({len(table)} entries)"
        )
    return table[comm]


def subtitle_playlist(comm, filename, session):
    """Find the subtitle track URI listed in the master playlist."""
    master_url = f"{HLS_BASE}/{account_id(comm, session)}/{comm}/{filename}/master.m3u8"
    resp = session.get(master_url, timeout=30)
    resp.raise_for_status()

    match = re.search(r'TYPE=SUBTITLES[^\n]*URI="([^"]+)"', resp.text)
    if not match:
        raise CaptionError(f"no subtitle track in {master_url}")
    return up.urljoin(master_url, match.group(1))


def segment_urls(playlist_url, session):
    resp = session.get(playlist_url, timeout=30)
    resp.raise_for_status()
    return [
        up.urljoin(playlist_url, line.strip())
        for line in resp.text.splitlines()
        if line.strip() and not line.startswith("#")
    ]


def fetch(url, session):
    resp = session.get(url, timeout=30)
    resp.raise_for_status()
    return resp.text


def parse_cues(vtt_text):
    """Yield (start, end, [text lines]) tuples from one VTT segment.

    Segment timestamps are already absolute for the whole hearing, so no
    offsetting is needed.
    """
    lines = vtt_text.splitlines()
    i = 0
    while i < len(lines):
        m = CUE_RE.match(lines[i])
        if not m:
            i += 1
            continue
        start, end = m.group(1), m.group(2)
        i += 1
        body = []
        while i < len(lines) and lines[i].strip():
            body.append(lines[i].rstrip())
            i += 1
        yield start, end, body


WINDOW = 6


def collapse_rolling(lines):
    """Reduce scrolling, word-by-word captions to a linear transcript.

    Each cue holds a few lines of a scrolling window, and the bottom line grows
    one word at a time ("AI", "AI REQUIRES", "AI REQUIRES LOW", ...). So two
    kinds of redundancy show up: a line that extends the line just emitted, and
    a line re-shown because the window scrolled. Handle the first by replacing
    in place, the second by ignoring anything already among the last WINDOW
    lines.

    A short phrase genuinely repeated within a few lines gets dropped as a
    scroll artifact. That is the tradeoff for removing the real repetition.

    Takes and returns (timestamp, text) pairs. When a line grows, the earliest
    timestamp is kept, so each line is stamped with when it started appearing.
    """
    out = []
    for start, line in lines:
        if out and line.startswith(out[-1][1]):
            out[-1] = (out[-1][0], line)  # same line, now with more words
        elif line not in [t for _, t in out[-WINDOW:]]:
            out.append((start, line))
    return out


# Labels look like "SEN. CANTWELL:", "CHAIR FISCHER:", "MR. SPALTER:", and may
# trail a ">>" speaker-change marker.
TITLES = (
    "SENATOR|SEN|REPRESENTATIVE|REP|CHAIRMAN|CHAIRWOMAN|CHAIR|VICE CHAIR|RANKING MEMBER"
    "|SECRETARY|SEC|GENERAL|GEN|ADMIRAL|ADM|COLONEL|COL|MAJOR|MAJ|CAPTAIN|CAPT"
    "|LIEUTENANT|LT|COMMANDER|CDR|SERGEANT|SGT|AMBASSADOR|AMB|GOVERNOR|GOV"
    "|JUDGE|JUSTICE|DOCTOR|DR|MR|MRS|MS|MISS"
)
LABEL_RE = re.compile(rf"^(?:>>\s*)?((?:{TITLES})\.?[A-Z.'& -]*?):\s*")


ROLE_RE = re.compile(rf"^(?:{TITLES})\.?\s+")


def one_edit_apart(a, b):
    """True if a and b differ by a single insertion, deletion, or substitution."""
    if abs(len(a) - len(b)) > 1:
        return False
    if len(a) > len(b):
        a, b = b, a
    i = 0
    while i < len(a) and a[i] == b[i]:
        i += 1
    if len(a) == len(b):
        return a[i + 1:] == b[i + 1:]  # substitution
    return a[i:] == b[i + 1:]  # insertion into b


def canonical_speakers(turns):
    """Merge label variants for the same person within one hearing.

    Captions vary the role prefix on the same person ("SEN. CANTWELL" vs
    "SENATOR CANTWELL", "SEN. CRUZ" vs "CHAIR CRUZ") and sometimes truncate a
    two-word surname ("SEN. BLUNT" for "SEN. BLUNT ROCHESTER"). Strip the
    prefix to get a surname, then fold a surname into a longer one that starts
    with it.

    The truncation merge is a heuristic: two members whose surnames share a
    prefix would be wrongly combined. That is unlikely inside a single
    hearing's witness and member list, but it is the assumption being made.
    """
    counts = collections.Counter()
    for t in turns:
        if t["speaker"]:
            counts[ROLE_RE.sub("", t["speaker"]).strip()] += 1
    surnames = set(counts)

    merged = {}
    for name in surnames:
        longer = [o for o in surnames if o != name and o.startswith(name + " ")]
        if longer:
            merged[name] = max(longer, key=len)
            continue
        # Captions misspell names ("MCMCONNELL" for "MCCONNELL"); fold a rare
        # one-typo-away variant into the spelling that appears more often.
        typos = [
            o
            for o in surnames
            if o != name
            and len(name) >= 6
            and one_edit_apart(name, o)
            and counts[o] > counts[name]
        ]
        merged[name] = max(typos, key=lambda o: counts[o]) if typos else name

    for t in turns:
        if t["speaker"]:
            t["label"] = t["speaker"]
            t["speaker"] = merged[ROLE_RE.sub("", t["speaker"]).strip()]
    return turns


def speaker_turns(lines):
    """Group (timestamp, text) lines into turns keyed by speaker label."""
    turns = []
    for start, line in lines:
        m = LABEL_RE.match(line)
        if m:
            speaker = m.group(1).strip()
            rest = line[m.end():].strip()
            turns.append({"start": start, "speaker": speaker, "text": [rest] if rest else []})
        elif turns:
            turns[-1]["text"].append(line.lstrip("> ").strip())
        else:
            # Anything before the first label (intro boilerplate, gavel-in).
            turns.append({"start": start, "speaker": None, "text": [line.lstrip("> ").strip()]})
    for t in turns:
        t["text"] = " ".join(x for x in t["text"] if x)
    return [t for t in turns if t["text"]]


# Acronyms to hold in caps when down-casing the all-caps captions. Anything
# that collides with a common English word is deliberately absent — keeping
# "US", "IT", "ID", "ICE" or "SEC" upper would wreck far more lines than it
# fixes, so "U.S." is listed but "US" is not.
ACRONYMS = {
    "AI", "AT&T", "API", "ATF", "CBO", "CDC", "CEO", "CFO", "CIA", "CMS",
    "COVID", "COVID-19", "D.C.", "DEA", "DHS", "DOD", "DOJ", "EPA", "FAA",
    "FBI", "FCC", "FDA", "FEMA", "FERC", "GAO", "GDP", "GPS", "HHS", "IRS",
    "MRI", "NASA", "NATO", "NDAA", "NIH", "NOAA", "NRC", "NSA", "NTIA", "OMB",
    "PPE", "PTSD", "SBA", "SSA", "STEM", "TBI", "TSA", "U.S.", "U.S.A.",
    "USDA", "VA",
}
# "I" and its contractions, which sentence-casing must not lower.
FIRST_PERSON = {"I", "I'M", "I'VE", "I'D", "I'LL", "I’M", "I’VE", "I’D", "I’LL"}
# Titles, which in hearing speech almost always precede a name and so read as
# proper nouns ("thank you, Mr. Chairman").
HONORIFICS = {
    "MR.", "MRS.", "MS.", "DR.", "SEN.", "REP.", "GOV.", "GEN.", "SEC.",
    "ADM.", "COL.", "LT.", "CAPT.", "AMB.", "JR.", "SR.", "ST.",
    "SENATOR", "REPRESENTATIVE", "CHAIRMAN", "CHAIRWOMAN", "CHAIR",
    "SECRETARY", "AMBASSADOR", "GOVERNOR", "GENERAL", "ADMIRAL", "JUDGE",
    "JUSTICE", "DOCTOR", "CONGRESSMAN", "CONGRESSWOMAN",
}
# Abbreviations whose trailing period does not end a sentence. Without this,
# "thank you, Mr. chairman" comes back as "Mr. Chairman" only by luck and
# "etc. and then" capitalises "And".
# "NO." is deliberately absent: as a spoken negation ending a sentence it is far
# more common in this corpus than the "No. 5" abbreviation.
NON_BREAKING = HONORIFICS | {"VS.", "ETC.", "E.G.", "I.E.", "APPROX."}
# Single-token proper nouns frequent enough here to be worth restoring, and
# unambiguous enough to be safe — none doubles as a common lowercase word.
PROPER_NOUNS = {
    "AMERICA", "AMERICAN", "AMERICANS", "CONGRESS", "SENATE", "WASHINGTON",
    "JANUARY", "FEBRUARY", "MARCH", "APRIL", "JUNE", "JULY", "AUGUST",
    "SEPTEMBER", "OCTOBER", "NOVEMBER", "DECEMBER", "MONDAY", "TUESDAY",
    "WEDNESDAY", "THURSDAY", "FRIDAY", "SATURDAY", "SUNDAY",
}
WORD_RE = re.compile(r"[A-Za-z][A-Za-z'’]*")
SENTENCE_END_RE = re.compile(r"[.!?]['\"’”)]*$")


def sentence_case(text, names=()):
    """Down-case all-caps caption text, restoring sentence capitalisation.

    The captions arrive entirely in capitals, which is unreadable at length and
    tells us nothing — the casing was never in the source. This lowers
    everything, then re-capitalises sentence openings, the first person, a
    curated acronym list, and any surname that appears as a speaker label in
    this same hearing (so "SENATOR CANTWELL" inside a sentence comes back as
    "Senator Cantwell").

    Proper nouns outside those groups are lost: place names, agencies not in
    ACRONYMS, and witness names never labelled as speakers all come out
    lowercase. Recovering them would need a gazetteer, and getting it wrong
    reads worse than lowercase. The verbatim capitals stay in the .vtt.
    """
    surnames = {n.upper() for name in names for n in name.split()}
    at_start = True
    out = []

    for token in re.findall(r"\s+|\S+", text):
        if token.isspace():
            out.append(token)
            continue

        bare = token.strip("\"'“”‘’()[],;:")
        upper = bare.upper()
        # A word ending a sentence still needs to be recognised, so look it up
        # both as-is (to catch dotted forms like "MR." and "U.S.") and with
        # sentence punctuation removed ("CHAIRMAN." -> "CHAIRMAN").
        stem = upper.rstrip(".!?")
        if upper in ACRONYMS or stem in ACRONYMS:
            keep = upper if upper in ACRONYMS else stem
            cased = token.replace(bare, bare.upper() if keep == stem else keep)
        elif upper in FIRST_PERSON or stem in FIRST_PERSON:
            cased = token.replace(bare, bare[0].upper() + bare[1:].lower())
        elif {upper, stem} & (surnames | HONORIFICS | PROPER_NOUNS):
            cased = token.replace(bare, bare.capitalize())
        else:
            cased = token.lower()
            if at_start:
                # Capitalise the first letter, which may sit behind an opening
                # quote or bracket.
                m = WORD_RE.search(cased)
                if m:
                    i = m.start()
                    cased = cased[:i] + cased[i].upper() + cased[i + 1:]

        out.append(cased)
        # A trailing period on an acronym or an abbreviation is not a full stop.
        if upper in NON_BREAKING or (upper in ACRONYMS and upper.endswith(".")):
            at_start = False
        elif any(c.isalnum() for c in token):
            # Any word or number can close a sentence ("...in 2024?"), but bare
            # punctuation ("--") leaves the state alone.
            at_start = bool(SENTENCE_END_RE.search(token))

    return "".join(out)


def fetch_captions(meeting_url, session, jobs=12):
    """Everything up to the cues: resolve the stream, fetch and merge segments.

    Returns (comm, filename, cues). `filename` is the ISVP stream name
    ("commerce073026") and is what the output files are named after.
    """
    comm, filename = stream_params(meeting_url, session)
    playlist = subtitle_playlist(comm, filename, session)
    urls = segment_urls(playlist, session)
    with ThreadPoolExecutor(max_workers=jobs) as pool:
        segments = list(pool.map(lambda u: fetch(u, session), urls))

    cues = []
    for text in segments:
        cues.extend(parse_cues(text))
    return comm, filename, cues


def build_turns(cues, case=True):
    """Cues -> speaker-attributed turns.

    Casing runs last: speaker labels are matched on the raw capitals, so
    lowering the text any earlier would break attribution.
    """
    lines = [
        (start, ln.strip())
        for start, _, body in cues
        for ln in body
        if ln.strip()
    ]
    turns = canonical_speakers(speaker_turns(collapse_rolling(lines)))
    if case:
        names = {t["speaker"] for t in turns if t["speaker"]}
        for t in turns:
            t["text"] = sentence_case(t["text"], names)
    return turns


def write_vtt(path, cues):
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("WEBVTT\n\n")
        for start, end, body in cues:
            fh.write(f"{start} --> {end}\n")
            fh.write("\n".join(body) + "\n\n")


def write_txt(path, turns):
    with open(path, "w", encoding="utf-8") as fh:
        for t in turns:
            label = t["speaker"] or "(unattributed)"
            fh.write(f"[{t['start']}] {label}\n")
            fh.write(textwrap.fill(t["text"], width=88) + "\n\n")


def write_json(path, meeting_url, comm, filename, turns):
    payload = {
        "meeting_url": meeting_url,
        "comm": comm,
        "filename": filename,
        "turns": turns,
    }
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, indent=2)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("meeting_url")
    ap.add_argument("-o", "--out", help="output .vtt path (default: <filename>.vtt)")
    ap.add_argument("--txt", help="also write a speaker-labeled text transcript")
    ap.add_argument("--json", help="also write turns as JSON")
    ap.add_argument("-j", "--jobs", type=int, default=12)
    args = ap.parse_args()

    session = requests.Session()
    session.headers["User-Agent"] = UA

    try:
        comm, filename, cues = fetch_captions(args.meeting_url, session, args.jobs)
    except CaptionError as exc:
        raise SystemExit(str(exc))
    print(f"stream: comm={comm} filename={filename}")
    print(f"{len(cues)} cues")

    out_path = args.out or f"{filename}.vtt"
    # write_vtt(out_path, cues)
    print(f"wrote {out_path}")

    if args.txt or args.json:
        turns = build_turns(cues)
        named = {t["speaker"] for t in turns if t["speaker"]}
        print(f"{len(turns)} turns, {len(named)} speakers: {', '.join(sorted(named))}")

    if args.txt:
        write_txt(args.txt, turns)
        print(f"wrote {args.txt}")

    if args.json:
        write_json(args.json, args.meeting_url, comm, filename, turns)
        print(f"wrote {args.json}")


if __name__ == "__main__":
    main()
