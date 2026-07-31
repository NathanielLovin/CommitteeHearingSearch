"""Serve semantic search over the hearing chunk index.

Reads the ColBERT index built by `modal_ragatouille.py` out of the
`CommitteeHearings` volume and exposes it as a small JSON API:

    GET  /health                      index name, chunk count, build info
    GET  /committees                  facets: committee -> hearings, chunks
    GET  /hearings?committee=&chamber= hearing list, newest first
    GET|POST /search                  the actual search

    modal serve modal_search.py       # dev, hot-reloads
    modal deploy modal_search.py      # persistent URL

A hit carries everything needed to render a result and jump to the moment in
the video — committee, date, title, speaker, timestamp, and `video_url`
(YouTube deep link for House hearings; see chunk_captions.py for why Senate
hearings have no per-video id).
"""

from modal import App, Image, Volume, asgi_app

VOLUME_NAME = "CommitteeHearings"
VOLUME_ROOT = "/root/volume"
INDEX_NAME = "hearings_index"
INDEX_PATH = f"{VOLUME_ROOT}/ragatouille/colbert/indexes/{INDEX_NAME}"
# written by modal_ragatouille.index(); the API degrades to search-only if absent
FACETS_PATH = f"{VOLUME_ROOT}/hearings.json"

# See modal_ragatouille.py: RAGatouille imports `langchain.retrievers`, which
# langchain 1.x removed, so an unpinned install breaks `import ragatouille`.
LANGCHAIN_PIN = ("langchain==0.3.30", "langchain-core==0.3.86")

MAX_K = 100
# ColBERT applies k before we can filter on metadata, so a filtered query
# over-fetches and trims. Wide enough to survive a committee filter, bounded so
# a filtered query does not turn into a full scan.
OVERFETCH = 8


def download_colbert_model():
    from ragatouille import RAGPretrainedModel

    RAGPretrainedModel.from_pretrained("colbert-ir/colbertv2.0", index_root="ragatouille/")


# --------------------------------------------------------------------------- #
# request handling — module level so it can be exercised without a container
# --------------------------------------------------------------------------- #

def hit_to_result(hit: dict) -> dict:
    """Flatten a ColBERT hit and its metadata into one result object."""
    meta = hit.get("document_metadata") or {}
    return {
        "chunk_id": hit.get("document_id"),
        "score": hit.get("score"),
        "rank": hit.get("rank"),
        "text": hit.get("content"),
        "committee": meta.get("committee"),
        "chamber": meta.get("chamber"),
        "date": meta.get("date"),
        "title": meta.get("title"),
        "caption_name": meta.get("caption_name"),
        "speaker": meta.get("speaker"),
        "speaker_name": meta.get("speaker_name"),
        "speaker_role": meta.get("speaker_role"),
        "speaker_confidence": meta.get("speaker_confidence"),
        "start": meta.get("start"),
        "start_seconds": meta.get("start_seconds"),
        "video_url": meta.get("video_url"),
        "video_id": meta.get("video_id"),
        "meeting_url": meta.get("meeting_url"),
        "transcript_source": meta.get("source"),
    }


def matches(meta: dict, f: dict) -> bool:
    if f.get("committee") and meta.get("committee") != f["committee"]:
        return False
    if f.get("chamber") and meta.get("chamber") != f["chamber"]:
        return False
    if f.get("caption_name") and meta.get("caption_name") != f["caption_name"]:
        return False
    if f.get("speaker") and (meta.get("speaker") or "").upper() != f["speaker"].upper():
        return False
    date = meta.get("date") or ""
    if f.get("date_from") and date < f["date_from"]:
        return False
    if f.get("date_to") and date > f["date_to"]:
        return False
    return True


def plan_search(k: int, filters: dict, by_name: dict) -> tuple[int, list[str] | None]:
    """How many hits to ask ColBERT for, and which doc ids to restrict to.

    Restricting to one hearing is exact when the facets file says how many
    chunks it has: ids are `f"{caption_name}-{index:04d}"`. Otherwise a filtered
    query over-fetches, since ColBERT applies k before we see the metadata.
    """
    doc_ids = None
    name = filters.get("caption_name")
    if name and name in by_name:
        doc_ids = [f"{name}-{i:04d}" for i in range(by_name[name]["n_chunks"])]

    fetch = k if not filters else min(k * OVERFETCH, MAX_K * OVERFETCH)
    if doc_ids is not None:
        fetch = max(1, min(fetch, len(doc_ids)))
    return fetch, doc_ids


def build_response(query: str, k: int, filters: dict, hits: list[dict]) -> dict:
    kept = [h for h in hits if matches(h.get("document_metadata") or {}, filters)]
    return {
        "query": query,
        "k": k,
        "filters": filters,
        "n_results": min(len(kept), k),
        # a filtered query that fills every slot may have had more matches
        # below the over-fetch horizon
        "may_have_more": len(kept) > k or (bool(filters) and len(kept) >= k),
        "results": [hit_to_result(h) for h in kept[:k]],
    }


def clamp_k(k) -> int:
    return max(1, min(int(k or 10), MAX_K))


volume = Volume.from_name(VOLUME_NAME, create_if_missing=True)

image = (
    Image.debian_slim()
    .apt_install("git")
    .pip_install("ragatouille", "fastapi[standard]", "transformers<5.0.0", *LANGCHAIN_PIN)
    # bake the checkpoint into the image so a cold start does not hit HF
    .run_function(download_colbert_model)
)

app = App("committee-search", image=image)


@app.function(
    image=image,
    volumes={VOLUME_ROOT: volume},
    scaledown_window=300,
    timeout=150,
)
@asgi_app()
def api():
    import json
    from pathlib import Path

    from fastapi import FastAPI, HTTPException, Query
    from fastapi.middleware.cors import CORSMiddleware
    from pydantic import BaseModel
    from ragatouille import RAGPretrainedModel

    web = FastAPI(title="Committee Hearing Search")
    web.add_middleware(
        CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"]
    )

    if not Path(INDEX_PATH).exists():
        raise RuntimeError(
            f"no index at {INDEX_PATH} — run `modal run modal_ragatouille.py --upload`"
        )
    RAG = RAGPretrainedModel.from_index(INDEX_PATH)
    # first query pays the index load; do it at startup, not on a user request
    RAG.search("committee will come to order", k=1)

    hearings: list[dict] = []
    if Path(FACETS_PATH).exists():
        hearings = json.loads(Path(FACETS_PATH).read_text())
    else:
        print(f"warning: {FACETS_PATH} missing — /committees and /hearings will be "
              f"empty and per-hearing search falls back to metadata filtering")
    by_name = {h["caption_name"]: h for h in hearings}

    def run_search(query: str, k: int, filters: dict) -> dict:
        if not query or not query.strip():
            raise HTTPException(400, "query is required")
        k = clamp_k(k)
        active = {key: val for key, val in filters.items() if val}
        fetch, doc_ids = plan_search(k, active, by_name)
        if doc_ids is not None:
            hits = RAG.search(query, k=fetch, doc_ids=doc_ids)
        else:
            hits = RAG.search(query, k=fetch)
        return build_response(query, k, active, hits)

    class SearchRequest(BaseModel):
        query: str
        k: int = 10
        committee: str | None = None
        chamber: str | None = None
        caption_name: str | None = None
        speaker: str | None = None
        date_from: str | None = None
        date_to: str | None = None

    @web.get("/health")
    def health():
        return {
            "index": INDEX_NAME,
            "index_path": INDEX_PATH,
            "hearings": len(hearings),
            "chunks": sum(h.get("n_chunks", 0) for h in hearings),
            "facets_loaded": bool(hearings),
        }

    @web.get("/committees")
    def committees():
        tally: dict[tuple[str, str], dict] = {}
        for h in hearings:
            key = (h.get("chamber"), h.get("committee"))
            row = tally.setdefault(key, {
                "chamber": h.get("chamber"), "committee": h.get("committee"),
                "n_hearings": 0, "n_chunks": 0,
            })
            row["n_hearings"] += 1
            row["n_chunks"] += h.get("n_chunks", 0)
        return sorted(tally.values(), key=lambda r: -r["n_chunks"])

    @web.get("/hearings")
    def hearing_list(
        committee: str | None = None,
        chamber: str | None = None,
        limit: int = Query(200, le=5000),
    ):
        rows = hearings
        if committee:
            rows = [h for h in rows if h.get("committee") == committee]
        if chamber:
            rows = [h for h in rows if h.get("chamber") == chamber]
        rows = sorted(rows, key=lambda h: (h.get("date") or ""), reverse=True)
        return rows[:limit]

    @web.get("/search")
    def search_get(
        query: str,
        k: int = 10,
        committee: str | None = None,
        chamber: str | None = None,
        caption_name: str | None = None,
        speaker: str | None = None,
        date_from: str | None = None,
        date_to: str | None = None,
    ):
        return run_search(query, k, {
            "committee": committee, "chamber": chamber,
            "caption_name": caption_name, "speaker": speaker,
            "date_from": date_from, "date_to": date_to,
        })

    @web.post("/search")
    def search_post(req: SearchRequest):
        return run_search(req.query, req.k, {
            "committee": req.committee, "chamber": req.chamber,
            "caption_name": req.caption_name, "speaker": req.speaker,
            "date_from": req.date_from, "date_to": req.date_to,
        })

    return web
