"""Shared similarity helpers.

All similarity runs in the PANNs CNN14 embedding space (``track_vectors_embed``,
2048-dim): L2-normalize, then cosine is a dot product. No z-score, no per-user
weights. The old 60-dim DSP space (track_vectors / track_vectors_ki /
vector_norm_params, ``sim_weight_*``) was retired 2026-12-02.
"""
import numpy as np
from sqlalchemy import text
from sqlalchemy.orm import Session

from app import models

_ENRICH_SQL = text("""
    SELECT t.id, t.title, t.track_number, t.duration_ms, t.bitrate_kbps,
           t.format, t.play_count, t.album_id,
           al.title AS album_title, ar.id AS artist_id, ar.name AS artist_name
    FROM tracks t
    JOIN albums al ON al.id = t.album_id
    JOIN artists ar ON ar.id = al.artist_id
    WHERE t.id = ANY(:ids)
""")


def load_embedding_matrix(db: Session, dtype=np.float32):
    """Return ``(ids, matrix)`` for the PANNs embedding space (``track_vectors_embed``),
    L2-normalized so cosine is a dot product, or ``(None, None)`` if <2 rows.

    No z-score, no per-user weighting — a learned embedding has no weight-groups;
    cosine on the raw 2048-dim vectors is the intended metric.
    """
    rows = db.query(models.TrackVectorEmbed).all()
    if len(rows) < 2:
        return None, None
    ids = np.array([r.track_id for r in rows])
    matrix = np.array([r.embedding for r in rows], dtype=dtype)
    row_norms = np.linalg.norm(matrix, axis=1, keepdims=True)
    row_norms[row_norms == 0] = 1.0
    matrix /= row_norms
    return ids, matrix


def enrich_tracks(db: Session, ids) -> dict[int, dict]:
    """Map track id → enriched dict (album/artist joined) for the given ids.

    Fields match what ``playTrack()`` requires on the web client.
    """
    ids = list(ids)
    if not ids:
        return {}
    rows = db.execute(_ENRICH_SQL, {"ids": ids}).fetchall()
    return {row.id: dict(row._mapping) for row in rows}


def load_track_embeddings(db: Session, track_ids, dtype=np.float32) -> dict[int, np.ndarray]:
    """Map track id → L2-normalized embedding for the given ids (missing ids omitted)."""
    track_ids = list(track_ids)
    if not track_ids:
        return {}
    rows = (db.query(models.TrackVectorEmbed)
              .filter(models.TrackVectorEmbed.track_id.in_(track_ids)).all())
    out = {}
    for r in rows:
        v = np.array(r.embedding, dtype=dtype)
        n = np.linalg.norm(v)
        out[r.track_id] = v / n if n > 0 else v
    return out
