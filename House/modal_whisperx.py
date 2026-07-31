"""Transcribe hearing audio on Modal with WhisperX (faster-whisper + alignment).

Reads `/audio/<key>.m4a` from the CommitteeHearings volume and writes
`/transcripts/<key>.json` (segments plus word-level timings) and
`/transcripts/<key>.txt` back to the same volume. One container per hearing, so
six hearings run concurrently.

Why WhisperX rather than plain Whisper, for this corpus specifically:

- It runs VAD before ASR. Hearing audio opens with pre-gavel dead air (the
  Senate captions put openings around 00:15) and contains gavel recesses; plain
  Whisper hallucinates repeated text across long silence, and VAD cuts that off.
- The alignment pass gives word-level timestamps, which are what deep-links into
  video need and what a later diarization join would key on.

Diarization (pyannote) runs by default and is what makes speaker attribution
tractable: it supplies real turn boundaries and speaker clusters, so the naming
step downstream only has to map a dozen `SPEAKER_xx` clusters to names, rather
than guess a speaker for each of ~900 segments from conversational flow.

Diarization needs a HuggingFace token in the Modal secret `huggingface` (as
`HF_TOKEN`), and the token's account must have accepted the terms for
**`pyannote/speaker-diarization-community-1`** — that is whisperx 3.8.6's
pipeline, not the widely-cited `speaker-diarization-3.1`, and accepting 3.1
instead does not work (see the note at pipeline construction). Pass
`--no-diarize` to skip it.

Usage:
    modal run modal_whisperx.py                          # all six POC hearings
    modal run modal_whisperx.py --keys house_oversight_20260722
    modal run modal_whisperx.py --manifest-path audio/manifest.json   # the E&C corpus
    modal run modal_whisperx.py --no-diarize              # transcribe only
    modal run modal_whisperx.py --model large-v3          # if medium.en disappoints

`medium.en` is the default: English-only weights beat multilingual `medium` on
English audio for the same compute, and hearing audio is clean, close-miked
speech rather than the hard case Whisper needs a big model for. If accuracy on
proper nouns (member and agency names) turns out to be the weak point, the next
rung is `distil-large-v3` — roughly large-v3 accuracy at several times the
speed — before paying for full `large-v3`.
"""

from __future__ import annotations

import json
import time

import modal

VOLUME_NAME = "CommitteeHearings"
AUDIO_DIR = "/vol/audio"
OUT_DIR = "/vol/transcripts"
CACHE_DIR = "/vol/model-cache"

# whisperx 3.8.6's default. Accepting this repo's terms on huggingface.co is
# **required and unavoidable** — see the note at pipeline construction.
DIARIZE_MODEL = "pyannote/speaker-diarization-community-1"

# ctranslate2 >= 4.5 (a whisperx dependency) links against cuDNN 9, so the image
# has to ship it. The `-cudnn-runtime` CUDA 12.8 tag does, and 12.8 matches the
# cu128 wheels torch 2.8 pulls by default — mismatching these two is the usual
# cause of "Unable to load libcudnn_ops.so" at model load.
image = (
    modal.Image.from_registry(
        "nvidia/cuda:12.8.1-cudnn-runtime-ubuntu24.04", add_python="3.12"
    )
    .apt_install("ffmpeg", "git")
    .pip_install("whisperx==3.8.6", "huggingface_hub[hf_transfer]")
    .env(
        {
            # Keep every model download on the volume so only the first run pays
            # for it (large-v3 is ~3 GB).
            "HF_HOME": CACHE_DIR,
            "TORCH_HOME": CACHE_DIR,
            "HF_HUB_ENABLE_HF_TRANSFER": "1",
        }
    )
)

app = modal.App("committee-whisperx")
volume = modal.Volume.from_name(VOLUME_NAME, create_if_missing=True)


@app.function(
    image=image,
    gpu="A10G",
    volumes={"/vol": volume},
    # The E&C corpus has a much longer tail than the POC set did: three
    # full-committee markups run 7.3, 10.7, and 11.9 hours, apparently
    # livestreams left recording through recesses. At ~23x realtime a 12-hour
    # file needs ~30 min, but diarization on that length is the uncertain part,
    # so the ceiling is generous rather than tight.
    timeout=60 * 180,
    retries=modal.Retries(max_retries=1),
    secrets=[modal.Secret.from_name("huggingface")],
)
def transcribe(
    key: str,
    model_name: str = "medium.en",
    batch_size: int = 16,
    diarize: bool = True,
) -> dict:
    """Transcribe one hearing and write the results to the volume."""
    import os

    import whisperx

    os.makedirs(OUT_DIR, exist_ok=True)
    os.makedirs(CACHE_DIR, exist_ok=True)

    audio_path = f"{AUDIO_DIR}/{key}.m4a"
    if not os.path.exists(audio_path):
        raise FileNotFoundError(f"{audio_path} not on the volume")

    started = time.time()
    audio = whisperx.load_audio(audio_path)
    audio_secs = len(audio) / 16000
    print(f"[{key}] {audio_secs / 60:.0f} min of audio loaded", flush=True)

    # --- ASR ---------------------------------------------------------------
    model = whisperx.load_model(
        model_name,
        device="cuda",
        compute_type="float16",
        language="en",
        download_root=CACHE_DIR,
    )
    result = model.transcribe(audio, batch_size=batch_size)
    asr_done = time.time()
    print(
        f"[{key}] ASR: {len(result['segments'])} segments in "
        f"{asr_done - started:.0f}s ({audio_secs / (asr_done - started):.0f}x realtime)",
        flush=True,
    )

    # Free the ASR weights before the alignment model loads. Both fit at once
    # with medium.en on a 24 GB A10G, but large-v3 plus wav2vec2 does not.
    import gc

    import torch

    del model
    gc.collect()
    torch.cuda.empty_cache()

    # --- forced alignment for word-level timings ----------------------------
    align_model, metadata = whisperx.load_align_model(
        language_code="en", device="cuda", model_dir=CACHE_DIR
    )
    aligned = whisperx.align(
        result["segments"],
        align_model,
        metadata,
        audio,
        "cuda",
        return_char_alignments=False,
    )
    segments = aligned["segments"]
    words = sum(len(s.get("words", [])) for s in segments)
    print(f"[{key}] aligned {words} words in {time.time() - started:.0f}s", flush=True)

    # --- diarization -------------------------------------------------------
    n_speakers = None
    if diarize:
        del align_model
        gc.collect()
        torch.cuda.empty_cache()

        from whisperx.diarize import DiarizationPipeline

        token = os.environ.get("HF_TOKEN")
        if not token:
            raise RuntimeError(
                "HF_TOKEN missing — create the Modal secret with "
                "`modal secret create huggingface HF_TOKEN=hf_...`, or pass "
                "--no-diarize"
            )

        diar_started = time.time()
        # whisperx 3.8.6 uses `pyannote/speaker-diarization-community-1`, a
        # *different* gated repo from the `speaker-diarization-3.1` that most
        # instructions (including pyannote's own) tell you to accept. Accepting
        # 3.1 is not a substitute: setting `model_name` to 3.1 loads its config
        # but the embedding assets (`plda/xvec_transform.npz`) are still fetched
        # from community-1, so it 403s at the same place. The failure reads like
        # a bad token but isn't — the token authenticates fine; the account just
        # isn't on community-1's access list.
        pipeline = DiarizationPipeline(
            model_name=DIARIZE_MODEL, token=token, device="cuda"
        )
        # Speaker count is left unconstrained. A hearing's roster size isn't
        # known ahead of time — it ranges from 8 to 15+ across the validated
        # set — and pinning min/max wrongly is worse than letting clustering
        # decide.
        diar_segments = pipeline(audio)
        aligned = whisperx.assign_word_speakers(diar_segments, aligned)
        segments = aligned["segments"]
        n_speakers = len({s["speaker"] for s in segments if s.get("speaker")})
        print(
            f"[{key}] diarized: {n_speakers} speakers in "
            f"{time.time() - diar_started:.0f}s",
            flush=True,
        )

    elapsed = time.time() - started
    print(
        f"[{key}] total {elapsed:.0f}s ({audio_secs / elapsed:.0f}x realtime)",
        flush=True,
    )

    out = {
        "key": key,
        "model": model_name,
        "asr": "whisperx==3.8.6 / faster-whisper",
        "language": result.get("language", "en"),
        "audio_seconds": round(audio_secs, 1),
        "runtime_seconds": round(elapsed, 1),
        "diarized": bool(diarize),
        "diarization": "pyannote/speaker-diarization-3.1" if diarize else None,
        "n_speaker_clusters": n_speakers,
        "segments": segments,
    }

    with open(f"{OUT_DIR}/{key}.json", "w") as fh:
        json.dump(out, fh, ensure_ascii=False)

    # A plain-text rendering, for eyeballing and for diffing against the
    # caption-derived transcripts already in the repo.
    with open(f"{OUT_DIR}/{key}.txt", "w") as fh:
        for seg in segments:
            stamp = time.strftime("%H:%M:%S", time.gmtime(seg.get("start") or 0))
            who = seg.get("speaker") or ("UNASSIGNED" if diarize else "")
            prefix = f"[{stamp}] {who}: " if who else f"[{stamp}] "
            fh.write(f"{prefix}{(seg.get('text') or '').strip()}\n")

    volume.commit()

    return {
        "key": key,
        "segments": len(segments),
        "words": words,
        "speakers": n_speakers,
        "audio_minutes": round(audio_secs / 60, 1),
        "runtime_seconds": round(elapsed, 1),
        "speed": round(audio_secs / elapsed, 1),
    }


@app.local_entrypoint()
def main(
    keys: str = "",
    manifest_path: str = "",
    model: str = "medium.en",
    batch_size: int = 16,
    diarize: bool = True,
    include_poc: bool = False,
):
    """Fan out over the hearings, one container each.

    `keys` is a comma-separated list. `manifest_path` points at
    `audio/manifest.json` or `ec_hearings.json`; with neither, the POC set runs.
    """
    if keys:
        wanted = [k.strip() for k in keys.split(",") if k.strip()]
    elif manifest_path:
        import manifest

        entries = manifest.load(manifest_path, include_poc=include_poc)
        # Shortest first. Containers start in this order, so most of the corpus
        # is transcribed and committed to the volume before the multi-hour
        # markups begin — if diarization can't survive a 12-hour file, that
        # shows up with the cheap work already banked rather than at the front
        # of the queue. `duration_s` is absent from raw crawler output, in which
        # case this degrades to the manifest's own order.
        entries.sort(key=lambda e: e.get("duration_s") or 0)
        wanted = [e["key"] for e in entries]
    else:
        from poc_hearings import POC

        wanted = [h["key"] for h in POC]

    print(
        f"transcribing {len(wanted)} hearings with {model}"
        f"{' + pyannote diarization' if diarize else ''}\n"
    )

    results = []
    for res in transcribe.starmap(
        [(k, model, batch_size, diarize) for k in wanted]
    ):
        results.append(res)
        print(
            f"  {res['key']:32} {res['audio_minutes']:>6} min  "
            f"{res['words']:>7} words  "
            f"{str(res['speakers'] or '-'):>3} spk  "
            f"{res['runtime_seconds']:>5}s  {res['speed']:>5}x realtime"
        )

    total_audio = sum(r["audio_minutes"] for r in results)
    total_run = sum(r["runtime_seconds"] for r in results)
    print(
        f"\n{len(results)} hearings, {total_audio:.0f} min audio, "
        f"{total_run / 60:.1f} GPU-minutes -> /transcripts on {VOLUME_NAME}"
    )
