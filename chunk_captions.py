#!/usr/bin/env python3
"""Chunk hearing transcripts into passages sized for a ColBERT / RAGatouille index.

Handles both transcript sources, sniffed per file:

- Senate captions from download_captions.py
  (`hearings/<committee>/captions/<name>.json`) — VTT timestamps, `start` only,
  live-ASR rolling echo. Metadata joins from `hearings/index.csv`.
- WhisperX turns from House/modal_whisperx.py + assign_speakers.py
  (`House/turns/<key>.json`) — float `start`/`end`, diarization `confidence`,
  and a roster giving each label a real name and role. Metadata joins from
  `House/house_hearings.json` / `ec_hearings.json` by detail-page URL, and the
  YouTube `video_id` from the pipeline manifest via `House/manifest.py`.

Chunks respect speaker turns: a chunk never starts mid-sentence, and it only
spans a speaker change when the piece on either side is too short to stand on
its own. Every chunk carries a start time, so a hit can be deep-linked into the
hearing video or audio.

    python chunk_captions.py -o chunks.jsonl                    # Senate captions
    python chunk_captions.py House/turns -o house_chunks.jsonl  # WhisperX turns
    python chunk_captions.py commerce finance --csv chunks.csv
    python chunk_captions.py --target-words 250 --overlap-words 50 -o chunks.jsonl

The CSV form matches what modal_ragatouille.py expects to read: a text column,
a document id, and metadata columns.
"""

from __future__ import annotations

import argparse
import csv
import json
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parent
HEARINGS = ROOT / "hearings"
INDEX_CSV = HEARINGS / "index.csv"
HOUSE_INDEX = ROOT / "House" / "house_hearings.json"

# ColBERT truncates documents (RAGatouille's max_document_length is in tokens).
# Hearing text runs ~1.35 tokens/word, so 180 words lands near 250 tokens with
# room for a prepended title line.
TARGET_WORDS = 180
MAX_WORDS = 260
MIN_WORDS = 40
OVERLAP_WORDS = 40

SENT_SPLIT = re.compile(r"(?<=[.!?])\s+")
WS = re.compile(r"\s+")
# "-- 20 24" and "1 5 percent": ASR splits digit groups it heard as separate
# tokens. Rejoin runs of short numeric tokens.
SPACED_DIGITS = re.compile(r"\b(\d{1,2})(?: (\d{2}))+\b")


# --------------------------------------------------------------------------- #
# text normalization
# --------------------------------------------------------------------------- #

def normalize(text: str) -> str:
    text = WS.sub(" ", text).strip()
    text = text.replace("--", " -- ")
    return WS.sub(" ", text).strip()


def join_spaced_digits(text: str) -> str:
    return SPACED_DIGITS.sub(lambda m: m.group(0).replace(" ", ""), text)


def _key(sentence: str) -> str:
    return re.sub(r"[^a-z0-9 ]", "", sentence.lower()).strip()


def dedupe_sentences(sentences: list[str]) -> list[str]:
    """Drop the rolling-caption echo that survives collapse_rolling.

    The live captioner re-shows the tail of one sentence at the head of the
    next, so a turn reads "It is terrific to be here with everyone. It is
    terrific to be here with I want to..." Any sentence that is an exact
    repeat, or a prefix, of one of its two neighbours is dropped.
    """
    out: list[str] = []
    for sent in sentences:
        k = _key(sent)
        if not k:
            continue
        dropped = False
        for prev in out[-2:]:
            p = _key(prev)
            if k == p or (len(k) >= 20 and (p.startswith(k) or k.startswith(p))):
                # keep whichever is longer — the fuller version is the real one
                if len(k) > len(p):
                    out[out.index(prev)] = sent
                dropped = True
                break
        if not dropped:
            out.append(sent)
    return out


def split_sentences(text: str) -> list[str]:
    return [s.strip() for s in SENT_SPLIT.split(text) if s.strip()]


# --------------------------------------------------------------------------- #
# timestamps
# --------------------------------------------------------------------------- #

def to_seconds(stamp: str | float | None) -> float | None:
    """Accept either a VTT `HH:MM:SS.mmm` string or plain seconds.

    Senate captions carry the former, the WhisperX turns in House/turns/ the
    latter.
    """
    if stamp is None or stamp == "":
        return None
    if isinstance(stamp, (int, float)):
        return round(float(stamp), 3)
    parts = str(stamp).split(":")
    try:
        parts = [float(p) for p in parts]
    except ValueError:
        return None
    total = 0.0
    for p in parts:
        total = total * 60 + p
    return round(total, 3)


def to_stamp(seconds: float | None) -> str | None:
    if seconds is None:
        return None
    h, rem = divmod(max(seconds, 0.0), 3600)
    m, s = divmod(rem, 60)
    return f"{int(h):02d}:{int(m):02d}:{s:06.3f}"


# --------------------------------------------------------------------------- #
# units: one sentence, with the speaker and an interpolated time
# --------------------------------------------------------------------------- #

@dataclass
class Unit:
    text: str
    words: int
    speaker: str | None
    label: str | None
    start: float | None
    end: float | None
    confidence: str | None = None


def turn_units(turns: list[dict], clean: bool) -> list[Unit]:
    """Flatten turns to timed sentences.

    Sentence times are interpolated by word position within a turn. A turn's
    span comes from its own `end` where the source publishes one (WhisperX);
    Senate captions carry only `start`, so the span is bounded by the next
    turn's start, and the final turn is estimated from the hearing's own
    speaking rate.
    """
    starts = [to_seconds(t.get("start")) for t in turns]
    ends = [to_seconds(t.get("end")) for t in turns]
    texts = []
    for t in turns:
        text = normalize(t.get("text") or "")
        if clean:
            text = join_spaced_digits(text)
        sents = split_sentences(text)
        if clean:
            sents = dedupe_sentences(sents)
        texts.append(sents)

    # words per second, for the tail of the transcript
    spans = [
        (sum(len(s.split()) for s in texts[i]), starts[i + 1] - starts[i])
        for i in range(len(turns) - 1)
        if starts[i] is not None and starts[i + 1] is not None
        and starts[i + 1] > starts[i]
    ]
    total_words = sum(w for w, _ in spans)
    total_secs = sum(d for _, d in spans)
    wps = (total_words / total_secs) if total_secs > 0 else 2.5

    units: list[Unit] = []
    for i, (turn, sents) in enumerate(zip(turns, texts)):
        if not sents:
            continue
        counts = [len(s.split()) for s in sents]
        n_words = sum(counts) or 1
        start = starts[i]
        own_end = ends[i]
        nxt = next((s for s in starts[i + 1:] if s is not None), None)
        if start is None:
            end = None
        elif own_end is not None and own_end > start:
            end = own_end
        elif nxt is not None and nxt > start:
            end = nxt
        else:
            end = start + n_words / wps

        seen = 0
        for sent, count in zip(sents, counts):
            if start is None or end is None:
                u_start = u_end = None
            else:
                span = end - start
                u_start = round(start + span * seen / n_words, 3)
                u_end = round(start + span * (seen + count) / n_words, 3)
            units.append(
                Unit(sent, count, turn.get("speaker"), turn.get("label"),
                     u_start, u_end, turn.get("confidence"))
            )
            seen += count
    return units


# --------------------------------------------------------------------------- #
# chunking
# --------------------------------------------------------------------------- #

@dataclass
class Chunk:
    units: list[Unit] = field(default_factory=list)

    @property
    def words(self) -> int:
        return sum(u.words for u in self.units)

    @property
    def speakers(self) -> list[str]:
        out: list[str] = []
        for u in self.units:
            name = u.speaker or "UNATTRIBUTED"
            if name not in out:
                out.append(name)
        return out

    def dominant(self) -> str | None:
        tally: dict[str | None, int] = {}
        for u in self.units:
            tally[u.speaker] = tally.get(u.speaker, 0) + u.words
        return max(tally, key=lambda k: tally[k]) if tally else None


def chunk_units(
    units: list[Unit],
    target: int = TARGET_WORDS,
    maximum: int = MAX_WORDS,
    minimum: int = MIN_WORDS,
    overlap: int = OVERLAP_WORDS,
) -> list[Chunk]:
    """Pack sentences into chunks of ~target words.

    Break points, in priority order: at a speaker change once the chunk is
    long enough to be useful, then at target words, then hard at `maximum`.
    Short exchanges ("Thank you, Senator.") merge forward rather than becoming
    their own chunk, which keeps a question and its answer together.
    """
    chunks: list[Chunk] = []
    cur = Chunk()
    carried = 0  # words of `cur` that are overlap from the previous chunk
    for unit in units:
        if cur.units:
            speaker_change = unit.speaker != cur.units[-1].speaker
            over_max = cur.words + unit.words > maximum
            at_target = cur.words >= target
            early_break = speaker_change and cur.words >= max(minimum, target // 2)
            if over_max or at_target or early_break:
                chunks.append(cur)
                tail = _tail(cur.units, overlap)
                cur = Chunk(units=list(tail))
                carried = sum(u.words for u in tail)
        cur.units.append(unit)
    if cur.units:
        # a trailing chunk that is only overlap plus a scrap adds nothing — fold
        # its new sentences back into the previous chunk instead
        fresh = cur.words - carried if chunks else cur.words
        if chunks and fresh < minimum // 2:
            chunks[-1].units.extend(cur.units[len(_tail(chunks[-1].units, overlap)):])
        else:
            chunks.append(cur)
    return chunks


def _tail(units: list[Unit], overlap: int) -> list[Unit]:
    """Trailing sentences totalling up to `overlap` words, for context carry."""
    if overlap <= 0:
        return []
    out: list[Unit] = []
    total = 0
    for u in reversed(units):
        if total + u.words > overlap and out:
            break
        out.insert(0, u)
        total += u.words
    return out


# --------------------------------------------------------------------------- #
# metadata
# --------------------------------------------------------------------------- #

def load_index() -> dict[tuple[str, str], dict]:
    """Map (committee, caption_name) -> hearing metadata from index.csv."""
    meta: dict[tuple[str, str], dict] = {}
    if not INDEX_CSV.exists():
        print(f"warning: {INDEX_CSV} missing, chunks will have no title/date", file=sys.stderr)
        return meta
    with INDEX_CSV.open(newline="") as fh:
        for row in csv.DictReader(fh):
            name = (row.get("caption_name") or "").strip()
            if not name:
                continue
            meta[(row["committee"], name)] = {
                "date": row.get("date") or None,
                "title": row.get("title") or None,
                "url": row.get("url") or None,
            }
    return meta


def load_video_index() -> dict[str, dict]:
    """Map hearing key -> the pipeline entry carrying its YouTube `video_id`.

    House video is YouTube (see House/video_source.md), and the id is already
    resolved by the audio/transcription pipeline, so it is read from there
    rather than re-scraped. `audio/manifest.json` is the richest source — it is
    keyed by the same key the turns files use and only holds hearings whose
    audio landed — with the POC set and the E&C crawl filling in anything not
    yet downloaded.
    """
    out: dict[str, dict] = {}
    sys.path.insert(0, str(ROOT / "House"))
    try:
        import manifest as house_manifest
    except Exception as exc:
        print(f"warning: House/manifest.py unavailable ({exc}); "
              f"chunks will have no video_id", file=sys.stderr)
        return out
    finally:
        sys.path.pop(0)

    groups: list[list[dict]] = []
    # lowest priority first — later groups overwrite earlier ones
    ec = ROOT / "House" / "ec_hearings.json"
    if ec.exists():
        try:
            groups.append(house_manifest.from_crawler(json.loads(ec.read_text()), quiet=True))
        except Exception as exc:
            print(f"warning: {ec}: {exc}", file=sys.stderr)
    groups.append(house_manifest.load(None))  # POC set
    if house_manifest.AUDIO_MANIFEST.exists():
        try:
            groups.append(house_manifest.load(
                house_manifest.AUDIO_MANIFEST, quiet=True, include_poc=True))
        except Exception as exc:
            print(f"warning: {house_manifest.AUDIO_MANIFEST}: {exc}", file=sys.stderr)

    for group in groups:
        for entry in group:
            if entry.get("key"):
                out[entry["key"]] = entry
    return out


def load_house_index() -> dict[str, dict]:
    """Index the House crawls for title/URL lookup, by URL and by date.

    The WhisperX docs carry a synthesized title ("Agriculture, 2026-07-22,
    testimony from …") and no URL of their own, so the real title comes from
    here. By-URL is the reliable join — the pipeline manifest knows each
    hearing's detail page. By-date is the fallback, and it is ambiguous when a
    committee meets several times in a day.
    """
    by_url: dict[str, dict] = {}
    by_date: dict[tuple[str, str], list[dict]] = {}

    if HOUSE_INDEX.exists():
        try:
            data = json.loads(HOUSE_INDEX.read_text())
        except (OSError, ValueError) as exc:
            print(f"warning: {HOUSE_INDEX}: {exc}", file=sys.stderr)
            data = {}
        for committee, rows in (data or {}).items():
            for row in rows or []:
                if url := (row.get("url") or "").strip():
                    by_url.setdefault(url, row)
                if date := (row.get("date") or "").strip():
                    by_date.setdefault((committee, date), []).append(row)

    # Energy & Commerce has its own crawl and is absent from house_hearings.json
    ec = ROOT / "House" / "ec_hearings.json"
    if ec.exists():
        try:
            for row in json.loads(ec.read_text()) or []:
                if url := (row.get("url") or "").strip():
                    by_url.setdefault(url, row)
        except (OSError, ValueError) as exc:
            print(f"warning: {ec}: {exc}", file=sys.stderr)

    return {"by_url": by_url, "by_date": by_date}


# House labels are already canonical ("REP. NEWHOUSE", "CHIEF SCHULTZ"), so a
# surname is the title stripped off. TITLES is shared with the caption pipeline
# so the two sources canonicalize the same way; the extras are titles that only
# show up in House rosters.
EXTRA_TITLES = "CHIEF|ACTING|HON|HONORABLE|PROFESSOR|PROF|SHERIFF|MAYOR|DIRECTOR|COMMISSIONER"
try:
    from download_captions import TITLES as _CAPTION_TITLES
except Exception:  # pragma: no cover — keep the chunker standalone
    _CAPTION_TITLES = (
        "SENATOR|SEN|REPRESENTATIVE|REP|CHAIRMAN|CHAIRWOMAN|CHAIR|VICE CHAIR"
        "|RANKING MEMBER|SECRETARY|SEC|GENERAL|GEN|DR|MR|MRS|MS|MISS"
    )
TITLE_PREFIX_RE = re.compile(rf"^(?:{_CAPTION_TITLES}|{EXTRA_TITLES})\.?\s+")
UNKNOWN_LABELS = {"UNKNOWN", "UNIDENTIFIED", "SPEAKER", ""}


def surname(label: str | None) -> str | None:
    """'REP. NEWHOUSE' -> 'NEWHOUSE'; 'UNKNOWN' -> None."""
    if not label:
        return None
    name = label.strip().rstrip(":").strip()
    while True:
        stripped = TITLE_PREFIX_RE.sub("", name)
        if stripped == name:
            break
        name = stripped
    return None if name.upper() in UNKNOWN_LABELS else name


# --------------------------------------------------------------------------- #
# loaders — one per transcript source, both yielding the same Doc
# --------------------------------------------------------------------------- #

@dataclass
class Doc:
    source: str
    doc_id: str
    committee: str
    chamber: str
    turns: list[dict]
    title: str | None = None
    date: str | None = None
    meeting_url: str | None = None
    comm: str | None = None
    roster: dict[str, dict] = field(default_factory=dict)
    # Senate captions are live ASR with a rolling-window echo; WhisperX output
    # is not, and running the dedup on it would eat real repetition.
    clean_default: bool = True
    video_id: str | None = None       # YouTube id, House only
    video_source: str | None = None   # "youtube" | "isvp"


KEY_DATE_RE = re.compile(r"_(20\d\d)(\d{2})(\d{2})(?!\d)")


def load_senate_captions(path: Path, index: dict, _house: dict, _video: dict) -> Doc:
    doc = json.loads(path.read_text())
    committee = path.parent.parent.name
    name = doc.get("filename") or path.stem
    meta = index.get((committee, name), {})
    return Doc(
        source="senate-captions",
        doc_id=name,
        committee=committee,
        chamber="senate",
        turns=doc.get("turns") or [],
        title=meta.get("title"),
        date=meta.get("date"),
        meeting_url=doc.get("meeting_url") or meta.get("url"),
        comm=doc.get("comm") or committee,
        clean_default=True,
        # Senate video is ISVP, which has no per-video id: the stream is built
        # from comm + caption_name (see download_captions.py).
        video_source="isvp",
    )


def load_whisperx_turns(path: Path, index: dict, house: dict, video: dict) -> Doc:
    """House/turns/*.json — diarized WhisperX turns with an LLM speaker pass."""
    doc = json.loads(path.read_text())
    key = doc.get("key") or path.stem
    committee = doc.get("committee") or (key.split("_")[1] if "_" in key else key)
    chamber = doc.get("chamber") or ("senate" if key.startswith("senate_") else "house")

    date = None
    if m := KEY_DATE_RE.search(key):
        date = f"{m.group(1)}-{m.group(2)}-{m.group(3)}"
    title, url = doc.get("title"), None

    # the pipeline manifest knows this hearing's video and detail page
    entry = video.get(key, {})
    video_id = entry.get("video_id")
    video_source = entry.get("source")
    url = entry.get("page") or None

    if chamber == "senate":
        # these are re-transcriptions of Senate hearings already in index.csv
        meta = index.get((committee, key.removeprefix("senate_")), {})
        title = meta.get("title") or title
        date = meta.get("date") or date
        url = meta.get("url") or url
    elif row := house["by_url"].get(url or ""):
        title = row.get("title") or title
        date = row.get("date") or date
    elif date:
        matches = house["by_date"].get((committee, date)) or []
        if len(matches) == 1:
            title = matches[0].get("title") or title
            url = url or matches[0].get("url")
        elif matches:
            print(f"note: {key} matches {len(matches)} House hearings on {date} "
                  f"and has no page URL to join on, keeping the transcript's "
                  f"own title", file=sys.stderr)

    roster = {
        p["label"]: p
        for p in ((doc.get("roster") or {}).get("people") or [])
        if p.get("label")
    }
    turns = [
        {
            "text": t.get("text"),
            "start": t.get("start"),
            "end": t.get("end"),
            "label": t.get("speaker"),
            "speaker": surname(t.get("speaker")),
            "confidence": t.get("confidence"),
        }
        for t in (doc.get("turns") or [])
    ]
    return Doc(
        source="whisperx-turns",
        doc_id=key,
        committee=committee,
        chamber=chamber,
        turns=turns,
        title=title,
        date=date,
        meeting_url=url,
        comm=doc.get("comm") or entry.get("comm") or committee,
        roster=roster,
        clean_default=False,
        video_id=video_id,
        video_source=video_source,
    )


def segment_turns(segments: list[dict]) -> list[dict]:
    """Group diarized WhisperX segments into turns by speaker cluster.

    `House/transcripts/*.json` is the pre-naming output: speakers are cluster
    ids on individual words, not people. A segment's cluster is the one holding
    most of its words, and consecutive segments sharing a cluster become one
    turn — the same shape the named `turns/` files have, minus the names.
    """
    turns: list[dict] = []
    for seg in segments:
        text = (seg.get("text") or "").strip()
        if not text:
            continue
        tally: dict[str | None, int] = {}
        for word in seg.get("words") or []:
            if spk := word.get("speaker"):
                tally[spk] = tally.get(spk, 0) + 1
        cluster = max(tally, key=lambda k: tally[k]) if tally else None
        if turns and turns[-1]["label"] == cluster:
            turns[-1]["text"] += " " + text
            turns[-1]["end"] = seg.get("end")
        else:
            turns.append({
                "text": text,
                "start": seg.get("start"),
                "end": seg.get("end"),
                # the cluster is all we know; it separates voices without
                # claiming to identify them
                "label": cluster,
                "speaker": cluster,
            })
    return turns


def load_whisperx_segments(path: Path, index: dict, house: dict, video: dict) -> Doc:
    """House/transcripts/*.json — WhisperX output before assign_speakers.py."""
    doc = json.loads(path.read_text())
    key = doc.get("key") or path.stem
    entry = video.get(key, {})
    committee = entry.get("committee") or (key.split("_")[1] if "_" in key else key)

    date = None
    if m := KEY_DATE_RE.search(key):
        date = f"{m.group(1)}-{m.group(2)}-{m.group(3)}"
    url = entry.get("page") or None
    title = entry.get("title") or None
    if row := house["by_url"].get(url or ""):
        title = row.get("title") or title
        date = row.get("date") or date

    return Doc(
        source="whisperx-clusters",
        doc_id=key,
        committee=committee,
        chamber=entry.get("chamber") or "house",
        turns=segment_turns(doc.get("segments") or []),
        title=title,
        date=date,
        meeting_url=url,
        comm=committee,
        clean_default=False,
        video_id=entry.get("video_id"),
        video_source=entry.get("source"),
    )


class NotATranscript(Exception):
    """No `turns` or `segments` — a crawler listing, not a transcript."""


def load_doc(path: Path, index: dict, house: dict, video: dict) -> Doc:
    """Sniff which transcript schema `path` holds and load it."""
    try:
        head = json.loads(path.read_text())
    except ValueError as exc:
        raise ValueError(f"unreadable JSON: {exc}") from exc
    if not isinstance(head, dict):
        raise NotATranscript(path)
    if "turns" in head:
        if "chamber" in head or "cluster_mapping" in head:
            return load_whisperx_turns(path, index, house, video)
        return load_senate_captions(path, index, house, video)
    if "segments" in head:
        return load_whisperx_segments(path, index, house, video)
    raise NotATranscript(path)


# --------------------------------------------------------------------------- #
# driver
# --------------------------------------------------------------------------- #

def caption_files(targets: list[str]) -> list[Path]:
    """Resolve committee names, directories, or explicit files to JSON paths."""
    if not targets:
        dirs = [p for p in sorted(HEARINGS.glob("*/captions"))]
        return [f for d in dirs for f in sorted(d.glob("*.json"))]

    files: list[Path] = []
    for target in targets:
        path = Path(target)
        if path.is_file():
            files.append(path)
            continue
        found: list[Path] = []
        for cand in (path, HEARINGS / target / "captions", HEARINGS / target):
            if not cand.is_dir():
                continue
            # a committee dir holds the JSON directly; a parent like `hearings`
            # or `.` needs a walk to reach the per-committee captions dirs
            found = (sorted(cand.glob("*.json"))
                     or sorted(cand.glob("*/captions/*.json"))
                     or sorted(cand.rglob("*.json")))
            if found:
                break
        if found:
            files.extend(found)
        else:
            print(f"warning: no transcripts found for {target!r}", file=sys.stderr)
    return dedupe_paths(files)


def dedupe_paths(paths: list[Path]) -> list[Path]:
    """Drop repeats, and prefer the named transcript when both exist.

    Overlapping targets (`hearings` plus `commerce`) must not double-index. The
    other case is one hearing appearing in both `House/turns` (named speakers)
    and `House/transcripts` (bare diarization clusters) — the named one wins.
    """
    seen: set[Path] = set()
    out: list[Path] = []
    for p in paths:
        key = p.resolve()
        if key not in seen:
            seen.add(key)
            out.append(p)

    named = {p.stem for p in out if p.parent.name == "turns"}
    return [p for p in out
            if not (p.parent.name == "transcripts" and p.stem in named)]


CONFIDENCE_RANK = {"high": 3, "medium": 2, "low": 1}

SPEAKER_SOURCE = {
    "senate-captions": "caption-label",   # what the live captioner typed
    "whisperx-turns": "named",            # diarization + LLM speaker assignment
    "whisperx-clusters": "cluster",       # diarization only — not a person
}


def chunk_hearing(path: Path, index: dict, house: dict, video: dict, args) -> list[dict]:
    doc = load_doc(path, index, house, video)
    clean = doc.clean_default if args.clean is None else args.clean

    units = turn_units(doc.turns, clean=clean)
    chunks = chunk_units(
        units,
        target=args.target_words,
        maximum=args.max_words,
        minimum=args.min_words,
        overlap=args.overlap_words,
    )

    records = []
    for i, chunk in enumerate(chunks):
        text = " ".join(u.text for u in chunk.units)
        speaker = chunk.dominant()
        if args.prefix_title and doc.title:
            head = f"{doc.title} ({doc.committee}, {doc.date or 'n.d.'})"
            if speaker:
                head += f" -- {speaker}"
            text = f"{head}: {text}"
        starts = [u.start for u in chunk.units if u.start is not None]
        ends = [u.end for u in chunk.units if u.end is not None]
        labels: list[str] = []
        for u in chunk.units:
            if u.label and u.label not in labels:
                labels.append(u.label)
        confidences = [u.confidence for u in chunk.units if u.confidence]
        person = next(
            (doc.roster[l] for l in labels if l in doc.roster), {}
        ) if doc.roster else {}
        records.append(
            {
                "chunk_id": f"{doc.doc_id}-{i:04d}",
                "source": doc.source,
                "chamber": doc.chamber,
                "committee": doc.committee,
                "caption_name": doc.doc_id,
                "date": doc.date,
                "title": doc.title,
                "meeting_url": doc.meeting_url,
                "comm": doc.comm,
                "chunk_index": i,
                "n_chunks": len(chunks),
                "speaker": speaker,
                "speakers": chunk.speakers,
                "labels": labels,
                # roster fields exist only on the named WhisperX side
                "speaker_name": person.get("name"),
                "speaker_role": person.get("role"),
                # how much the speaker field is worth: a caption label, an
                # LLM-assigned name, or a bare diarization cluster
                "speaker_source": SPEAKER_SOURCE.get(doc.source),
                # worst per-turn diarization confidence in the chunk
                "speaker_confidence": (
                    min(confidences, key=lambda c: CONFIDENCE_RANK.get(c, 0))
                    if confidences else None
                ),
                "start": to_stamp(min(starts) if starts else None),
                "start_seconds": min(starts) if starts else None,
                "end_seconds": max(ends) if ends else None,
                "video_source": doc.video_source,
                "video_id": doc.video_id,
                "video_url": video_deeplink(doc, min(starts) if starts else None),
                "n_words": len(text.split()),
                "text": text,
            }
        )
    return records


def video_deeplink(doc: Doc, start: float | None) -> str | None:
    """A URL that opens the video at this passage.

    YouTube honours `&t=<seconds>s`, and House WhisperX timings are relative to
    the full video, so the link lands on the passage. Senate ISVP has no
    equivalent query parameter, so those chunks carry no deep link — the
    `comm`/`caption_name` pair plus `start` is what a player needs there.
    """
    if not doc.video_id or doc.video_source != "youtube":
        return None
    url = f"https://www.youtube.com/watch?v={doc.video_id}"
    return f"{url}&t={int(start)}s" if start else url


CSV_COLUMNS = [
    "chunk_id", "source", "chamber", "committee", "caption_name", "date",
    "title", "meeting_url", "comm", "chunk_index", "n_chunks", "speaker",
    "speakers", "labels", "speaker_name", "speaker_role", "speaker_source",
    "speaker_confidence",
    "start", "start_seconds", "end_seconds", "video_source", "video_id",
    "video_url", "n_words", "text",
]


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("targets", nargs="*", metavar="TARGET",
                    help="committee names, directories, or transcript files "
                         "(default: every hearings/*/captions dir; pass "
                         "House/turns for the WhisperX transcripts)")
    ap.add_argument("-o", "--out", help="write JSONL here (default: chunks.jsonl unless --csv)")
    ap.add_argument("--csv", help="also (or instead) write a flat CSV for RAGatouille")
    ap.add_argument("--target-words", type=int, default=TARGET_WORDS)
    ap.add_argument("--max-words", type=int, default=MAX_WORDS)
    ap.add_argument("--min-words", type=int, default=MIN_WORDS)
    ap.add_argument("--overlap-words", type=int, default=OVERLAP_WORDS)
    ap.add_argument("--prefix-title", action="store_true",
                    help="prepend hearing title/speaker to each chunk's text")
    ap.add_argument("--clean", dest="clean", action="store_true", default=None,
                    help="force ASR cleanup on (sentence-echo dedup, spaced "
                         "digits); default is on for Senate captions, off for "
                         "WhisperX transcripts, which have no rolling echo")
    ap.add_argument("--no-clean", dest="clean", action="store_false",
                    help="force ASR cleanup off")
    args = ap.parse_args()

    if not args.out and not args.csv:
        args.out = "chunks.jsonl"

    index = load_index()
    house = load_house_index()
    video = load_video_index()
    files = caption_files(args.targets)
    if not files:
        print("no caption files found", file=sys.stderr)
        return 1

    jsonl = open(args.out, "w") if args.out else None
    csv_fh = open(args.csv, "w", newline="") if args.csv else None
    writer = None
    if csv_fh:
        writer = csv.DictWriter(csv_fh, fieldnames=CSV_COLUMNS)
        writer.writeheader()

    total = 0
    words = 0
    per_committee: dict[str, int] = {}
    per_source: dict[str, int] = {}
    unmatched = 0
    with_video = 0
    missing_video: set[str] = set()
    skipped = 0
    for path in files:
        try:
            records = chunk_hearing(path, index, house, video, args)
        except NotATranscript:
            # a walked directory turns up meetings.json, hearings.json, etc.
            skipped += 1
            continue
        except Exception as exc:  # one bad file should not lose the run
            print(f"error: {path}: {exc}", file=sys.stderr)
            continue
        if records and not records[0]["title"]:
            unmatched += 1
        for rec in records:
            total += 1
            words += rec["n_words"]
            per_committee[rec["committee"]] = per_committee.get(rec["committee"], 0) + 1
            per_source[rec["source"]] = per_source.get(rec["source"], 0) + 1
            if rec["video_id"]:
                with_video += 1
            elif rec["chamber"] == "house":
                missing_video.add(rec["caption_name"])
            if jsonl:
                jsonl.write(json.dumps(rec) + "\n")
            if writer:
                row = dict(rec)
                row["speakers"] = "|".join(row["speakers"])
                row["labels"] = "|".join(row["labels"])
                writer.writerow(row)
    if jsonl:
        jsonl.close()
    if csv_fh:
        csv_fh.close()

    if not total:
        print("no chunks produced", file=sys.stderr)
        return 1
    print(f"{len(files)} hearings -> {total} chunks, {words:,} words "
          f"({words / total:.0f} words/chunk avg)")
    if len(per_source) > 1:
        print("  by source: " + ", ".join(f"{s} {n}" for s, n in per_source.items()))
    if skipped:
        print(f"  skipped {skipped} JSON files with no transcript turns")
    if with_video:
        print(f"  {with_video} chunks carry a youtube video_id and deep link")
    if missing_video:
        print(f"  {len(missing_video)} House hearing(s) with no video_id: "
              + ", ".join(sorted(missing_video)[:5]))
    if unmatched:
        print(f"{unmatched} hearings had no title from index.csv/house_hearings.json")
    for comm, n in sorted(per_committee.items(), key=lambda kv: -kv[1]):
        print(f"  {comm:16s} {n}")
    for out in (args.out, args.csv):
        if out:
            print(f"wrote {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
