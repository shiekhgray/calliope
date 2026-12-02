"""PANNs CNN14 audio embeddings → track_vectors_embed (the default similarity space).

A pretrained 2048-dim audio embedding captures genre/instrumentation/vocal character
holistically — it decisively beat the hand-crafted 60-dim vector in owner A/B (see
prd/vector-tuning.md). Runs on the host V100 via CUDA when visible (decode-bound, with
parallel decode); falls back to CPU (~4.5s/track on the i7-10700K, inference-bound).

Imports torch/panns lazily and stubs matplotlib (panns_inference imports pyplot only
for unused plotting), so importing this module is cheap and the HTTP server startup
is unaffected — mirrors how index.py keeps librosa out of the hot path.
"""
import os
import sys

import numpy as np
from sqlalchemy import text
from sqlalchemy.orm import Session

MUSIC_ROOT = os.environ.get("MUSIC_ROOT", "/music")
SR = 32000
BATCH = 50
DECODE_WORKERS = int(os.environ.get("EMBED_DECODE_WORKERS", "6"))


def _load_model():
    import types
    mpl = types.ModuleType("matplotlib")
    mpl.pyplot = types.ModuleType("matplotlib.pyplot")
    sys.modules.setdefault("matplotlib", mpl)
    sys.modules.setdefault("matplotlib.pyplot", mpl.pyplot)
    import torch
    from panns_inference import AudioTagging
    torch.set_num_threads(max(1, (os.cpu_count() or 4)))
    device = "cuda" if torch.cuda.is_available() else "cpu"
    print(f"Embeddings: using {device}"
          + (f" ({torch.cuda.get_device_name(0)})" if device == "cuda" else ""), flush=True)
    return AudioTagging(checkpoint_path=None, device=device)


def _load_audio(fp):
    import librosa
    y, _ = librosa.load(fp, sr=SR, mono=True)
    return y


def build_embeddings(db: Session, update_status=None):
    """Embed every track whose track_vectors_embed row is missing or stale (mtime
    mismatch). Incremental + idempotent — safe to call at the end of each index run.
    """
    rows = db.execute(text("""
        SELECT t.id, t.file_path, e.file_mtime AS stored_mtime
        FROM tracks t
        LEFT JOIN track_vectors_embed e ON e.track_id = t.id
    """)).fetchall()

    todo = []
    for r in rows:
        fp = os.path.join(MUSIC_ROOT, r.file_path)
        if os.path.exists(fp):
            mtime = int(os.path.getmtime(fp))
            if r.stored_mtime is None or r.stored_mtime != mtime:
                todo.append((r.id, fp, mtime))

    if update_status:
        update_status(to_index=len(todo), indexed=0)
    if not todo:
        print("Embeddings: up to date.", flush=True)
        return

    print(f"Embeddings: {len(todo)} tracks to embed", flush=True)
    model = _load_model()
    ok = fail = 0
    batch = []

    def flush():
        if batch:
            db.execute(
                text("INSERT INTO track_vectors_embed (track_id, embedding, file_mtime) "
                     "VALUES (:tid, :emb, :mt) ON CONFLICT (track_id) DO UPDATE "
                     "SET embedding = EXCLUDED.embedding, file_mtime = EXCLUDED.file_mtime"),
                batch,
            )
            db.commit()

    # With CNN14 on GPU, decode (MP3 → 32kHz mono) is the bottleneck, so decode ahead
    # on a small thread pool (libsndfile/soxr release the GIL). Bounded look-ahead keeps
    # memory flat (~40MB per 5-min track).
    from collections import deque
    from concurrent.futures import ThreadPoolExecutor
    pool = ThreadPoolExecutor(max_workers=DECODE_WORKERS)
    pending = deque()
    it = iter(todo)

    def refill():
        while len(pending) < DECODE_WORKERS * 2:
            nxt = next(it, None)
            if nxt is None:
                return
            pending.append((nxt, pool.submit(_load_audio, nxt[1])))

    refill()
    i = 0
    while pending:
        (tid, fp, mtime), fut = pending.popleft()
        refill()
        i += 1
        try:
            y = fut.result()
            _, emb = model.inference(y[None, :])
            batch.append({"tid": tid, "emb": str(emb[0].tolist()), "mt": mtime})
            ok += 1
        except Exception as e:
            fail += 1
            print(f"Embeddings: error on {os.path.basename(fp)}: {e}", file=sys.stderr, flush=True)
        if len(batch) >= BATCH:
            flush(); batch = []
            if update_status:
                update_status(indexed=i)
    flush()
    pool.shutdown()
    print(f"Embeddings: done (ok={ok} fail={fail})", flush=True)


if __name__ == "__main__":
    # Manual full/incremental rebuild:  docker compose exec indexer python -m app.embeddings
    from .database import engine  # reuse the configured engine
    with Session(engine) as _db:
        build_embeddings(_db)
