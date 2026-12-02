"""Indexing pipeline: PANNs embeddings → Music Map placement.

The 60-dim hand-crafted DSP vector (MFCC/chroma/tempo/…, track_vectors) was retired
2026-12-02 — the PANNs embedding is the only similarity space now.
"""
import sys

from sqlalchemy.orm import Session

from .database import engine


def run_indexing(update_status):
    """Embed new/changed tracks, then place them on the Music Map."""
    with Session(engine) as db:
        # PANNs audio embeddings. Incremental: only embeds new/changed tracks.
        try:
            from .embeddings import build_embeddings
            build_embeddings(db, update_status)
        except Exception as e:
            print(f"Indexer: embedding build failed: {e}", file=sys.stderr, flush=True)

        # Keep the Music Map atlas current: place any new tracks into the frozen
        # UMAP embedding (cheap) and refresh default clusters.
        try:
            from .mapping import build_map
            build_map(db, full_refit=False)
        except Exception as e:
            print(f"Indexer: map build failed: {e}", file=sys.stderr, flush=True)

    print("Indexer: done", flush=True)
