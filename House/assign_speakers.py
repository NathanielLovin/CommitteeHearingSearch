#!/usr/bin/env python3
"""Put names on the diarized speaker clusters in a WhisperX transcript.

pyannote answers "how many people spoke and when did each of them speak"; it
cannot answer "which one is Senator Cruz", because voice clustering carries no
identity. But a hearing transcript is unusually rich in identity evidence: the
chair gavels in by name, introduces each witness with title and affiliation,
and recognizes each member explicitly ("the gentlelady from Washington is
recognized for five minutes"). Witnesses address members by name back.

So the naming problem is small and checkable. Two calls to the Claude API per
hearing:

1. **Roster** — read the opening and extract everyone who speaks or is
   introduced, with role, title, and the quote that establishes them.
2. **Mapping** — given that roster plus a profile of each `SPEAKER_xx` cluster
   (speaking time, turn count, representative excerpts), map each cluster to a
   name.

That is ~15 decisions per hearing against real acoustic turn boundaries, rather
than ~900 guesses from conversational flow. Both calls use the SDK's native
structured outputs (`messages.parse()` with Pydantic) rather than Instructor:
validation happens at the tool-call layer so the model retries on a schema
mismatch, and it composes with adaptive thinking without a translation layer.

**Clusters are not people.** Diarization splits one speaker across clusters
when their audio varies (phone line, moving off-mic) and merges two speakers
who sound alike. Mapping several clusters to one name is therefore allowed and
expected; the reverse — one cluster holding two people — is a diarization error
this step cannot fix, and shows up as a wrong attribution in scoring.

Usage:
    uv run python assign_speakers.py senate_commerce073026
    uv run python assign_speakers.py --all
    uv run python assign_speakers.py --score          # vs caption ground truth
"""

from __future__ import annotations

import argparse
import concurrent.futures as cf
import json
import re
import sys
from pathlib import Path
from typing import Literal

import anthropic
from pydantic import BaseModel, Field

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import manifest as manifest_mod  # noqa: E402
from download_captions import one_edit_apart  # noqa: E402
from poc_hearings import BY_KEY, POC  # noqa: E402

MODEL = "claude-opus-5"
HERE = Path(__file__).resolve().parent
TRANSCRIPTS = HERE / "transcripts"
TURNS = HERE / "turns"

# The roster pass reads the *entire* transcript, not just the opening. Reading
# only the introductions found 6 of 13 speakers at Commerce: witnesses are all
# introduced up front, but members drift in across the hearing and are named
# only when the chair recognizes them, an hour or more in. A full hearing is
# ~15k words / ~20k tokens, so there is no reason to truncate.

# Per-cluster excerpts sent to the mapping pass, and how much of each.
EXCERPTS_PER_CLUSTER = 6
EXCERPT_CHARS = 500


# --------------------------------------------------------------------------
# Schemas
# --------------------------------------------------------------------------
class Person(BaseModel):
    name: str = Field(description="Full name as best established, e.g. 'Ted Cruz'")
    label: str = Field(
        description="Short label used in the output, e.g. 'SEN. CRUZ' or "
        "'CHIEF SCHULTZ'. Must be unique within the roster."
    )
    role: Literal["chair", "ranking_member", "member", "witness", "staff", "other"]
    title: str = Field(default="", description="Office or job title, if stated")
    affiliation: str = Field(
        default="", description="State/party for members, org for witnesses"
    )
    evidence: str = Field(
        description="Short verbatim quote that establishes this person's identity"
    )


class Roster(BaseModel):
    people: list[Person]
    presiding: str = Field(
        default="", description="Label of the person who gavels in and presides"
    )
    notes: str = Field(default="", description="Anything ambiguous about who is present")


class ClusterName(BaseModel):
    cluster: str = Field(description="The cluster id being named, e.g. 'SPEAKER_03'")
    speaker: str = Field(
        description="A label from the roster, or the literal string UNKNOWN"
    )
    confidence: Literal["high", "medium", "low"]
    evidence: str = Field(
        description="What in this cluster's excerpts identifies the speaker"
    )


class ClusterMapping(BaseModel):
    mapping: list[ClusterName]
    notes: str = Field(
        default="",
        description="Clusters that look like the same person, or one cluster "
        "that appears to contain more than one person",
    )


# --------------------------------------------------------------------------
# Prompts
# --------------------------------------------------------------------------
ROSTER_SYSTEM = """\
You identify who speaks at a congressional hearing from its transcript.

The transcript is machine-generated from hearing audio and carries no speaker
names. Read the whole thing and build a roster of everyone who speaks.

Read to the end. Witnesses are all introduced in the first few minutes, but
members arrive throughout and are named only when the chair recognizes them —
a member's only identifying mention can be 90 minutes in. A roster built from
the opening alone will miss half the room.

Evidence to rely on, in rough order of reliability:
- The chair gavels in and usually names the committee and the hearing.
- Witnesses are introduced by full name, title, and organization before they
  testify, and are often sworn in as a group.
- Members are recognized by name ("the gentleman from Ohio", "Senator
  Klobuchar is recognized for five minutes"). A state reference alone is not a
  name — only add a person when you can attach a surname to them.
- Speakers address each other by name ("Thank you, Mr. Chairman", "Chief
  Schultz").

Rules:
- Only include people you have textual evidence for. Do not add members from
  your own knowledge of committee membership, however confident you are that
  they serve on it — a member who did not attend must not appear.
- Names come through speech recognition and may be misspelled. Use the spelling
  the evidence best supports, and do not create a separate person for each
  variant spelling of one name.
- `label` is what downstream output uses. Prefer title plus surname
  ('SEN. CRUZ', 'REP. THOMPSON', 'CHIEF SCHULTZ', 'MS. BROWNE'). Keep labels
  unique: if two people share a surname, add a first initial.
"""

MAPPING_SYSTEM = """\
You match voice clusters from speaker diarization to named people at a
congressional hearing.

You get a roster of identified people and, for each `SPEAKER_xx` cluster, how
long it speaks, how many turns it takes, when it first speaks, and excerpts of
what it says. Return one entry per cluster.

What identifies a cluster:
- **Volume and shape of speech.** The presiding chair takes many short turns
  spread across the whole hearing — recognizing members, keeping time. A
  witness takes a few very long turns (opening statement, then answers). A
  rank-and-file member speaks in one concentrated five-minute block.
- **First-person statements.** "In my testimony" is a witness; "in my district"
  or "my constituents" is a member; "the committee will come to order",
  "without objection", and "the gentleman's time has expired" are the chair.
- **Being addressed.** A cluster whose excerpts are answers to "Chief Schultz,
  can you tell us…" is that witness. A cluster that says "Thank you, Mr.
  Chairman" is not the chair.
- **Order.** The first cluster to speak is usually the presiding chair; the
  second is often the ranking member.

Rules:
- `speaker` must be exactly a `label` from the roster, or the literal UNKNOWN.
- **Multiple clusters may map to the same person.** Diarization splits a single
  speaker when their audio changes — a witness on a video link, someone
  stepping away from the microphone, a chair handing off and returning. If two
  clusters look like one person, give them the same label and say so in
  `notes`.
- Use UNKNOWN rather than guessing. Small clusters are often crosstalk, a
  staffer, or an unintroduced participant, and hearings open with minutes of
  unlabeled room noise before the gavel. A wrong name is worse than UNKNOWN.
- If one cluster's excerpts clearly contain two different people, name the
  dominant one and flag it in `notes` — that is a diarization error, not
  something to solve by picking a compromise.
- Confidence is per cluster: `high` when excerpts name the speaker or are
  addressed to them, `low` when you are inferring from turn shape alone.
"""


# --------------------------------------------------------------------------
# Cluster profiling
# --------------------------------------------------------------------------
def cluster_turns(segments):
    """Group consecutive segments that share a diarization cluster."""
    turns = []
    for seg in segments:
        who = seg.get("speaker") or "UNASSIGNED"
        text = re.sub(r"\s+", " ", (seg.get("text") or "").strip())
        if not text:
            continue
        if turns and turns[-1]["cluster"] == who:
            turns[-1]["text"] += " " + text
            turns[-1]["end"] = seg.get("end")
        else:
            turns.append(
                {
                    "cluster": who,
                    "start": seg.get("start"),
                    "end": seg.get("end"),
                    "text": text,
                }
            )
    return turns


def profile_clusters(turns):
    """Summarize each cluster: time, turn count, and representative excerpts."""
    by_cluster: dict[str, list[dict]] = {}
    for t in turns:
        by_cluster.setdefault(t["cluster"], []).append(t)

    profiles = []
    for cluster, items in by_cluster.items():
        seconds = sum((t["end"] or t["start"] or 0) - (t["start"] or 0) for t in items)
        # The longest turns carry the most identifying content, but the first
        # turn matters too — that's where the gavel and self-introductions are.
        longest = sorted(items, key=lambda t: -len(t["text"]))
        picks = [items[0]] + [t for t in longest if t is not items[0]]
        excerpts = [t["text"][:EXCERPT_CHARS] for t in picks[:EXCERPTS_PER_CLUSTER]]
        profiles.append(
            {
                "cluster": cluster,
                "seconds": round(seconds, 1),
                "turns": len(items),
                "first_start": items[0]["start"],
                "excerpts": excerpts,
            }
        )
    return sorted(profiles, key=lambda p: p["first_start"] or 0)


def profile_block(profiles, total_seconds) -> str:
    out = []
    for p in profiles:
        mins, secs = divmod(int(p["first_start"] or 0), 60)
        share = p["seconds"] / max(1.0, total_seconds)
        out.append(
            f"### {p['cluster']}\n"
            f"speaks {p['seconds'] / 60:.1f} min ({share:.0%} of hearing) "
            f"across {p['turns']} turns; first speaks at {mins}:{secs:02d}\n"
            + "\n".join(f'  - "{e}"' for e in p["excerpts"])
        )
    return "\n\n".join(out)


def segment_lines(segments, lo, hi):
    out = []
    for i in range(lo, hi):
        seg = segments[i]
        mins, secs = divmod(int(seg.get("start") or 0), 60)
        who = seg.get("speaker") or "UNASSIGNED"
        text = re.sub(r"\s+", " ", (seg.get("text") or "").strip())
        out.append(f"{mins:>3}:{secs:02d} {who}: {text}")
    return "\n".join(out)


# --------------------------------------------------------------------------
# API passes
# --------------------------------------------------------------------------
def parse_or_raise(client, **kwargs):
    """Call messages.parse and insist on a validated object.

    `parsed_output` is None whenever the model didn't finish emitting the
    structured output — in practice because adaptive thinking consumed the whole
    `max_tokens` budget before the tool call, which shows up as
    `stop_reason == "max_tokens"`. Reading `.mapping` off that None was the
    original failure: an `AttributeError` that named neither the hearing's real
    problem nor the response's stop reason. Retry once with more room, then give
    up loudly.
    """
    resp = client.messages.parse(**kwargs)
    if resp.parsed_output is not None:
        return resp.parsed_output

    if resp.stop_reason == "max_tokens":
        retry = dict(kwargs)
        retry["max_tokens"] = min(kwargs.get("max_tokens", MAX_TOKENS) * 2, 64000)
        # Less thinking leaves more of the budget for the answer itself.
        retry["output_config"] = {**kwargs.get("output_config", {}), "effort": "medium"}
        resp = client.messages.parse(**retry)
        if resp.parsed_output is not None:
            return resp.parsed_output

    raise RuntimeError(
        f"no structured output (stop_reason={resp.stop_reason}, "
        f"max_tokens={kwargs.get('max_tokens')})"
    )


def published_witnesses(entry: dict) -> str:
    """Format the committee's own witness list, when the crawl captured one.

    Energy & Commerce publishes witnesses in the event agenda, so for that
    corpus the hardest names — witness surnames and affiliations, which appear
    only once in the transcript and are the most likely to be garbled by ASR —
    arrive already spelled correctly. This is evidence the transcript cannot
    supply, not a substitute for it: the list says who was *scheduled*, and only
    the transcript shows who actually spoke.
    """
    names = [w for w in (entry.get("witnesses") or []) if w.strip()]
    if not names:
        return ""
    return (
        "\n\nWitness list published by the committee for this hearing:\n"
        + "\n".join(f"- {n}" for n in names)
        + "\n\nUse these spellings for anyone who appears in the transcript. "
        "Treat the list as scheduled attendance, not proof of participation — "
        "a listed witness who never speaks should not be on the roster, and a "
        "speaker who is not listed (members, staff) still belongs on it if the "
        "transcript identifies them.\n"
    )


def build_roster(client, entry, segments) -> Roster:
    body = segment_lines(segments, 0, len(segments))
    resp = client.messages.parse(
        model=MODEL,
        max_tokens=16000,
        thinking={"type": "adaptive"},
        output_config={"effort": "high"},
        system=ROSTER_SYSTEM,
        messages=[
            {
                "role": "user",
                "content": (
                    f"Hearing: {entry['title']}\n"
                    f"Chamber: {entry['chamber']}  Committee: {entry['committee']}\n\n"
                    f"{published_witnesses(entry)}"
                    "\nFull transcript. Each line is prefixed with its "
                    "diarization cluster, which has no identity of its own but "
                    "does tell you which lines share a voice:\n\n"
                    f"{body}\n\nBuild the roster."
                ),
            }
        ],
        output_format=Roster,
    )
    return resp.parsed_output


def map_clusters(client, entry, roster: Roster, profiles, total_seconds) -> ClusterMapping:
    lines = []
    for p in roster.people:
        bits = [f"{p.label} — {p.name}", p.role]
        if p.title:
            bits.append(p.title)
        if p.affiliation:
            bits.append(p.affiliation)
        bits.append(f'evidence: "{p.evidence[:200]}"')
        lines.append("- " + " | ".join(bits))

    roster_text = "\n".join(lines)
    if roster.presiding:
        roster_text += f"\n\nPresiding: {roster.presiding}"

    resp = client.messages.parse(
        model=MODEL,
        max_tokens=16000,
        thinking={"type": "adaptive"},
        output_config={"effort": "high"},
        system=MAPPING_SYSTEM,
        messages=[
            {
                "role": "user",
                "content": (
                    f"Hearing: {entry['title']}\n"
                    f"Chamber: {entry['chamber']}  Committee: {entry['committee']}\n\n"
                    f"Roster:\n{roster_text}\n\n"
                    f"Diarization produced {len(profiles)} clusters over "
                    f"{total_seconds / 60:.0f} minutes:\n\n"
                    f"{profile_block(profiles, total_seconds)}\n\n"
                    "Map every cluster."
                ),
            }
        ],
        output_format=ClusterMapping,
    )
    return resp.parsed_output


# --------------------------------------------------------------------------
# Driver
# --------------------------------------------------------------------------
def process(key: str, lookup: dict[str, dict] | None = None) -> dict:
    entry = (lookup or BY_KEY)[key]
    path = TRANSCRIPTS / f"{key}.json"
    if not path.exists():
        raise SystemExit(
            f"{path} missing — run: modal volume get CommitteeHearings "
            f"/transcripts/{key}.json {path}"
        )

    data = json.loads(path.read_text())
    if not data.get("diarized"):
        raise SystemExit(
            f"{key} was transcribed without diarization — re-run "
            f"`modal run modal_whisperx.py --keys {key}` first"
        )

    segments = data["segments"]
    turns = cluster_turns(segments)
    profiles = profile_clusters(turns)
    total = data.get("audio_seconds") or (segments[-1].get("end") or 0)

    client = anthropic.Anthropic()
    print(f"  {key}: {len(segments)} segments, {len(profiles)} clusters")

    roster = build_roster(client, entry, segments)
    print(f"    roster: {len(roster.people)} people, presiding={roster.presiding!r}")
    for p in roster.people:
        print(f"      {p.label:26} {p.role:15} {p.name}")

    mapping = map_clusters(client, entry, roster, profiles, total)
    by_cluster = {m.cluster: m for m in mapping.mapping}
    print("    cluster mapping:")
    for p in profiles:
        m = by_cluster.get(p["cluster"])
        name = m.speaker if m else "UNKNOWN"
        conf = m.confidence if m else "-"
        print(
            f"      {p['cluster']:14} {p['seconds'] / 60:>6.1f} min  "
            f"{p['turns']:>4} turns  ->  {name:24} ({conf})"
        )
    if mapping.notes:
        print(f"    notes: {mapping.notes}")

    named = []
    for t in turns:
        m = by_cluster.get(t["cluster"])
        named.append(
            {
                "speaker": m.speaker if m else "UNKNOWN",
                "cluster": t["cluster"],
                "confidence": m.confidence if m else "low",
                "start": t["start"],
                "end": t["end"],
                "text": t["text"],
            }
        )

    speakers = sorted({t["speaker"] for t in named} - {"UNKNOWN"})
    total_words = sum(len(t["text"].split()) for t in named)
    unknown_words = sum(
        len(t["text"].split()) for t in named if t["speaker"] == "UNKNOWN"
    )

    out = {
        "key": key,
        "title": entry["title"],
        "chamber": entry["chamber"],
        "committee": entry["committee"],
        "model": MODEL,
        "diarization": data.get("diarization"),
        "n_clusters": len(profiles),
        "n_turns": len(named),
        "n_speakers": len(speakers),
        "unknown_word_share": round(unknown_words / max(1, total_words), 3),
        "roster": roster.model_dump(),
        "cluster_mapping": mapping.model_dump(),
        "turns": named,
    }
    TURNS.mkdir(exist_ok=True)
    (TURNS / f"{key}.json").write_text(json.dumps(out, indent=1) + "\n")
    print(
        f"    {len(named)} turns, {len(speakers)} named speakers, "
        f"{out['unknown_word_share']:.1%} unattributed"
    )
    return out


# --------------------------------------------------------------------------
# Scoring against the caption-derived ground truth
# --------------------------------------------------------------------------
def hms(stamp: str) -> float:
    h, m, s = stamp.split(":")
    return int(h) * 3600 + int(m) * 60 + float(s)


# Stripped from the front of a label to isolate the surname. Needs to cover
# both caption prefixes and the titles the roster pass produces — a witness
# label can be `COMMISSIONER WATERMEYER` or `CHIEF SCHULTZ`, and missing one
# silently scores a correct attribution as wrong.
HONORIFICS = {
    "SEN", "SENATOR", "REP", "REPRESENTATIVE", "CONGRESSMAN", "CONGRESSWOMAN",
    "DELEGATE", "CHAIR", "CHAIRMAN", "CHAIRWOMAN", "VICE", "RANKING", "MEMBER",
    "MR", "MRS", "MS", "MISS", "DR", "HON", "HONORABLE", "THE",
    "SEC", "SECRETARY", "DEPUTY", "ASSISTANT", "ACTING", "UNDER", "DIRECTOR",
    "ADMINISTRATOR", "COMMISSIONER", "GOVERNOR", "MAYOR", "JUDGE", "JUSTICE",
    "PROFESSOR", "PROF", "AMBASSADOR", "INSPECTOR", "GENERAL", "GEN", "ADM",
    "ADMIRAL", "COL", "COLONEL", "MAJ", "MAJOR", "CAPT", "CAPTAIN", "LT",
    "LIEUTENANT", "SGT", "SERGEANT", "CHIEF", "PRESIDENT", "CEO", "CFO",
}


def surname(label: str | None) -> str:
    """Reduce a label to comparable surname tokens.

    Ground truth uses caption labels (`SEN. BLUNT ROCHESTER`, `MR. SPALTER`);
    predictions use roster labels, which carry richer titles
    (`COMMISSIONER WATERMEYER`). Strip leading honorifics until a real name
    token appears — repeatedly, since titles stack ("THE HONORABLE",
    "ACTING DIRECTOR").
    """
    if not label:
        return ""
    tokens = re.sub(r"[^A-Z ]", " ", label.strip().upper()).split()
    while tokens and tokens[0] in HONORIFICS:
        tokens.pop(0)
    # An all-honorific label (a bare "MR. CHAIRMAN") has no surname to compare.
    return " ".join(tokens)


def same_person(gt: str, pred: str) -> bool:
    """Whether two labels name the same person.

    Both sides are ASR output, so the same surname arrives spelled differently
    on each: the captions wrote `MR. RAMZANALI` and `MR. WATERMEIER` where the
    Whisper transcript supports `RAMZAN ALI` and `WATERMEYER`. Four tolerances,
    in order of how much they assume:

    1. exact surname match
    2. token overlap with containment — `SEN. BLUNT` (caption truncation) vs
       `BLUNT ROCHESTER`, and roster labels carrying a first name
    3. whitespace-insensitive match — `RAMZANALI` vs `RAMZAN ALI`
    4. one edit apart — `WATERMEIER` vs `WATERMEYER`, using the same helper
       `canonical_speakers` uses for this exact problem in the caption pipeline
    """
    a, b = surname(gt), surname(pred)
    if not a or not b:
        return False
    if a == b:
        return True

    at, bt = set(a.split()), set(b.split())
    if bool(at & bt) and (at <= bt or bt <= at):
        return True

    ja, jb = a.replace(" ", ""), b.replace(" ", "")
    if ja == jb:
        return True
    # A surname that is a prefix of a longer one is the same person: `BROWN` /
    # `BROWNE`, `BLUNT` / `BLUNTROCHESTER`. This is the fold `canonical_speakers`
    # already applies to caption labels, and it's safe well below the
    # substitution threshold because the shared prefix carries the evidence.
    short, long = sorted((ja, jb), key=len)
    if len(short) >= 4 and long.startswith(short):
        return True
    # A substitution mid-word is much weaker evidence, so require enough length
    # that the edit isn't most of the name (`HALL` vs `BALL` are two people).
    if min(len(ja), len(jb)) >= 6 and one_edit_apart(ja, jb):
        return True
    return False


def _score_at_offset(pred, gt, offset: float) -> dict:
    """Score with ground-truth timestamps shifted earlier by `offset` seconds."""
    spans = [
        (t["start"], t["end"], t["speaker"]) for t in pred if t["start"] is not None
    ]

    def predicted_at(t0: float, t1: float) -> str:
        """Whichever predicted speaker covers the most of [t0, t1]."""
        totals: dict[str, float] = {}
        for s0, s1, spk in spans:
            overlap = min(t1, s1 or s0) - max(t0, s0)
            if overlap > 0:
                totals[spk] = totals.get(spk, 0) + overlap
        return max(totals, key=totals.get) if totals else "UNKNOWN"

    # Caption turns carry a start but no end; the next turn's start is the end.
    starts = [hms(t["start"]) - offset for t in gt]
    ends = starts[1:] + [starts[-1] + 60]

    labeled = correct = wrong = missed = 0
    dur_labeled = dur_correct = 0.0
    confusions: dict[tuple[str, str], int] = {}

    for turn, t0, t1 in zip(gt, starts, ends):
        truth = turn.get("speaker")
        if not truth:  # the unattributed opening block
            continue
        labeled += 1
        dur = max(0.0, t1 - t0)
        dur_labeled += dur
        got = predicted_at(t0, t1)
        if got == "UNKNOWN":
            missed += 1
        elif same_person(truth, got):
            correct += 1
            dur_correct += dur
        else:
            wrong += 1
            confusions[(truth, got)] = confusions.get((truth, got), 0) + 1

    return {
        "offset": offset,
        "labeled_turns": labeled,
        "correct": correct,
        "wrong": wrong,
        "unknown": missed,
        "turn_accuracy": round(correct / max(1, labeled), 3),
        "time_weighted_accuracy": round(dur_correct / max(1e-9, dur_labeled), 3),
        "confusions": sorted(confusions.items(), key=lambda kv: -kv[1])[:8],
    }


def score(key: str) -> dict | None:
    """Compare named turns to the caption-derived labels for a Senate hearing.

    The two timelines are offset. A caption timestamp is when the text appeared
    on screen, and live ASR lags the speech that produced it — at Commerce the
    captioner's first line is stamped 00:15:46 for words Whisper places at
    00:15:40. That lag is roughly constant within a hearing but varies between
    them, so it is estimated here rather than hardcoded: sweep plausible
    offsets, take the best, and report which one was used. Scoring at a fixed
    offset of 0 would charge the attribution step for the captioner's latency.
    """
    pred_path = TURNS / f"{key}.json"
    gt_path = HERE.parent / f"{BY_KEY[key]['filename']}.json"
    if not pred_path.exists() or not gt_path.exists():
        return None

    pred = json.loads(pred_path.read_text())["turns"]
    gt = json.loads(gt_path.read_text())["turns"]

    candidates = [
        _score_at_offset(pred, gt, off / 2) for off in range(-4, 41)  # -2.0s .. +20.0s
    ]
    best = max(candidates, key=lambda s: s["turn_accuracy"])
    at_zero = next(c for c in candidates if c["offset"] == 0.0)
    return {
        "key": key,
        **best,
        "turn_accuracy_at_zero_offset": at_zero["turn_accuracy"],
    }


def main() -> int:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument("keys", nargs="*")
    ap.add_argument("--all", action="store_true")
    ap.add_argument("--score", action="store_true", help="score, don't re-run")
    ap.add_argument(
        "--manifest",
        help="audio/manifest.json or ec_hearings.json to use instead of the POC set",
    )
    ap.add_argument(
        "--include-poc",
        action="store_true",
        help="don't exclude the six POC hearings from a manifest",
    )
    ap.add_argument(
        "-j", "--jobs", type=int, default=4, help="hearings named in parallel"
    )
    args = ap.parse_args()

    entries = manifest_mod.load(args.manifest, include_poc=args.include_poc)
    lookup = manifest_mod.by_key(entries)

    keys = [e["key"] for e in entries] if args.all else args.keys
    if not keys and not args.score:
        ap.error("give a key, or --all, or --score")

    unknown = [k for k in keys if k not in lookup]
    if unknown:
        ap.error(f"not in the manifest: {', '.join(unknown[:5])}")

    if not args.score:
        if len(keys) == 1 or args.jobs <= 1:
            for key in keys:
                process(key, lookup)
        else:
            # Each hearing is two independent API calls, so these parallelize
            # cleanly. Failures are reported per hearing rather than aborting
            # the batch — one bad transcript shouldn't cost the other 125.
            failed = []
            with cf.ThreadPoolExecutor(args.jobs) as ex:
                futures = {ex.submit(process, k, lookup): k for k in keys}
                for fut in cf.as_completed(futures):
                    key = futures[fut]
                    try:
                        fut.result()
                    except Exception as exc:
                        failed.append((key, str(exc)[:120]))
                        print(f"  ! {key}: {exc}", file=sys.stderr)
            if failed:
                print(f"\n{len(failed)} hearing(s) failed:", file=sys.stderr)
                for key, why in failed:
                    print(f"  {key}: {why}", file=sys.stderr)

    scored = [
        s
        for s in (score(h["key"]) for h in POC if h["chamber"] == "senate")
        if s is not None
    ]
    if scored:
        print("\nScored against caption ground truth:")
        for s in scored:
            print(
                f"  {s['key']:26} {s['correct']}/{s['labeled_turns']} turns "
                f"({s['turn_accuracy']:.1%}), time-weighted "
                f"{s['time_weighted_accuracy']:.1%}, "
                f"{s['unknown']} unknown, {s['wrong']} wrong "
                f"[caption lag {s['offset']:+.1f}s; "
                f"{s['turn_accuracy_at_zero_offset']:.1%} uncorrected]"
            )
            for (truth, got), n in s["confusions"]:
                print(f"      {truth}  ->  {got}   x{n}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
