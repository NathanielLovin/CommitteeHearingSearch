"""Build a ColBERT index over hearing chunks on Modal.

Input is `chunks.csv` / `chunks.jsonl` from `chunk_captions.py` — one row per
passage, already sized for ColBERT, so `split_documents=False` and RAGatouille
indexes each row verbatim. `chunk_id` is the document id, and everything else
travels as metadata so a hit resolves to committee, date, speaker, and a
timestamped video deep link without a second lookup.

    modal run modal_ragatouille.py --upload            # push chunks.csv + index
    modal run modal_ragatouille.py --limit 2000        # small trial run
    modal run modal_ragatouille.py --chamber house
    modal run modal_ragatouille.py::search --query "spectrum auction authority"

The chunks file is not committed (100M+), so `--upload` copies the local one
into the volume before indexing. Without it, the copy already in the volume is
used.
"""

import csv
import json
import sys
import time
from pathlib import Path

import modal

app = modal.App("committee-search")
volume = modal.Volume.from_name("CommitteeHearings", create_if_missing=True)

VOLUME_ROOT = "/root/volume"
INDEX_NAME = "hearings_index"
LOCAL_CHUNKS = Path(__file__).resolve().parent / "chunks.csv"

# Fields carried into the index as metadata. Kept to scalars — ColBERT stores
# these verbatim and hands them back on every hit.
META_FIELDS = (
    "source", "chamber", "committee", "caption_name", "date", "title",
    "meeting_url", "comm", "speaker", "speaker_name", "speaker_role",
    "speaker_confidence", "start", "start_seconds", "end_seconds",
    "video_source", "video_id", "video_url", "n_words",
)
FLOAT_FIELDS = {"start_seconds", "end_seconds"}
INT_FIELDS = {"n_words"}

# RAGatouille 0.0.9 declares `langchain` unpinned, but imports
# `langchain.retrievers.document_compressors.base` at the top of
# RAGPretrainedModel.py. langchain 1.x deleted `langchain.retrievers`, so an
# unpinned install resolves to 1.x and `import ragatouille` dies with
# ModuleNotFoundError("No module named 'langchain.retrievers'"). 0.3.30 is the
# last release that ships the module; it also constrains langchain-core to
# <1.0, but that is pinned here too so the resolution is visible.
LANGCHAIN_PIN = ("langchain==0.3.30", "langchain-core==0.3.86")


def download_colbert_model():
    from ragatouille import RAGPretrainedModel

    RAGPretrainedModel.from_pretrained("colbert-ir/colbertv2.0", index_root="ragatouille/")


image = (
    modal.Image.from_registry(
        "nvidia/cuda:11.8.0-cudnn8-devel-ubuntu22.04", add_python="3.10"
    )
    .apt_install("git")
    .pip_install("ragatouille", "requests", "psutil", *LANGCHAIN_PIN)
    .pip_install("transformers==4.49", "numpy<2")
    .run_function(download_colbert_model, gpu="T4")
)

def load_chunks(path, limit=None, chamber=None, committee=None):
    """Read chunk records from a .csv or .jsonl written by chunk_captions.py."""
    path = Path(path)
    if not path.exists():
        raise FileNotFoundError(
            f"{path} not found — run chunk_captions.py, then pass --upload"
        )

    rows = []
    if path.suffix == ".jsonl":
        with path.open() as fh:
            for line in fh:
                rows.append(json.loads(line))
    else:
        csv.field_size_limit(1 << 24)
        with path.open(newline="") as fh:
            rows = list(csv.DictReader(fh))

    if chamber:
        rows = [r for r in rows if r.get("chamber") == chamber]
    if committee:
        rows = [r for r in rows if r.get("committee") == committee]
    # keep whole hearings contiguous, and make --limit reproducible
    rows.sort(key=lambda r: (r.get("caption_name") or "", int(r.get("chunk_index") or 0)))
    if limit:
        rows = rows[:limit]
    return rows


def to_collection(rows):
    """Split chunk records into ColBERT's three parallel lists."""
    collection, doc_ids, metadatas = [], [], []
    seen = set()
    for row in rows:
        text = (row.get("text") or "").strip()
        chunk_id = row.get("chunk_id")
        if not text or not chunk_id or chunk_id in seen:
            continue  # ColBERT needs unique ids and non-empty documents
        seen.add(chunk_id)
        collection.append(text)
        doc_ids.append(chunk_id)

        meta = {}
        for field in META_FIELDS:
            value = row.get(field)
            if value in (None, ""):
                continue
            if field in FLOAT_FIELDS:
                value = float(value)
            elif field in INT_FIELDS:
                value = int(value)
            meta[field] = value
        metadatas.append(meta)
    return collection, doc_ids, metadatas


@app.function(gpu="T4", image=image, timeout=86400, retries=0,
              volumes={VOLUME_ROOT: volume})
def index(chunks_name="chunks.csv", limit=None, chamber=None, committee=None):
    import subprocess

    subprocess.check_call([sys.executable, "-m", "pip", "uninstall", "-y", "faiss-cpu"])
    subprocess.check_call([sys.executable, "-m", "pip", "install", "faiss-gpu"])
    from ragatouille import RAGPretrainedModel

    rows = load_chunks(f"{VOLUME_ROOT}/{chunks_name}", limit, chamber, committee)
    collection, doc_ids, metadatas = to_collection(rows)
    if not collection:
        raise SystemExit("no chunks to index")

    committees = {m.get("committee") for m in metadatas}
    words = sum(m.get("n_words", 0) for m in metadatas)
    print(f"indexing {len(collection)} chunks, {words:,} words, "
          f"{len(committees)} committees")

    RAG = RAGPretrainedModel.from_pretrained(
        "colbert-ir/colbertv2.0", index_root=f"{VOLUME_ROOT}/ragatouille/"
    )
    path = RAG.index(
        index_name=INDEX_NAME,
        collection=collection,
        document_ids=doc_ids,
        document_metadatas=metadatas,
        # chunk_captions.py already sized these to ~250 tokens; let ColBERT
        # store them whole rather than re-splitting and losing the id/time
        # alignment that makes a hit deep-linkable
        split_documents=False,
        max_document_length=320,
    )
    write_facets(rows, metadatas)
    volume.commit()
    print(f"index written to {path}")
    return path


def write_facets(rows, metadatas):
    """Per-hearing summary for modal_search.py's facet endpoints.

    Cheap to build here (the rows are already in memory) and it saves the
    server parsing a 90 MB CSV on every cold start. `n_chunks` is what lets a
    single-hearing query enumerate `{caption_name}-{i:04d}` ids exactly instead
    of over-fetching and filtering.
    """
    hearings = {}
    for row, meta in zip(rows, metadatas):
        name = meta.get("caption_name")
        if not name:
            continue
        entry = hearings.setdefault(name, {
            "caption_name": name,
            "committee": meta.get("committee"),
            "chamber": meta.get("chamber"),
            "date": meta.get("date"),
            "title": meta.get("title"),
            "meeting_url": meta.get("meeting_url"),
            "video_id": meta.get("video_id"),
            "video_source": meta.get("video_source"),
            "transcript_source": meta.get("source"),
            "n_chunks": 0,
        })
        entry["n_chunks"] += 1
    out = Path(f"{VOLUME_ROOT}/hearings.json")
    out.write_text(json.dumps(sorted(
        hearings.values(), key=lambda h: (h.get("date") or "", h["caption_name"])
    )))
    print(f"wrote {out} — {len(hearings)} hearings")


@app.function(gpu="T4", image=image, timeout=1800, volumes={VOLUME_ROOT: volume})
def search(query, k=5):
    """Query the built index — the cheapest way to confirm it works."""
    from ragatouille import RAGPretrainedModel

    RAG = RAGPretrainedModel.from_index(
        f"{VOLUME_ROOT}/ragatouille/colbert/indexes/{INDEX_NAME}"
    )
    hits = RAG.search(query, k=k)
    return hits


@app.local_entrypoint()
def main(upload: bool = False, limit: int = 0, chamber: str = "",
         committee: str = "", chunks: str = str(LOCAL_CHUNKS)):
    # Modal builds the CLI from these annotations, so the filters arrive as
    # empty strings rather than None when unset.
    local = Path(chunks)
    if upload:
        if not local.exists():
            raise SystemExit(f"{local} not found — run chunk_captions.py first")
        size = local.stat().st_size / 1e6
        print(f"uploading {local.name} ({size:.0f} MB) to the volume")
        with volume.batch_upload(force=True) as batch:
            batch.put_file(local, f"/{local.name}")

    t0 = time.time()
    index.remote(chunks_name=local.name, limit=limit or None,
                 chamber=chamber or None, committee=committee or None)
    print(f"indexing complete in {(time.time() - t0) / 60:.1f} min")
