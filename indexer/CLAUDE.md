# Indexer — Calliope Similarity Engine

Separate Docker container (`python:3.12-slim`). Runs on port 8001. Does NOT serve the web — it processes audio files and writes feature vectors to the shared PostgreSQL database.

## HTTP API

```
POST /index       — start indexing; 202 Accepted, 409 if already running
GET  /status      — {"running": bool, "indexed": int, "to_index": int}
POST /map/rebuild — full UMAP re-fit of the Music Map atlas; 202, 409 if busy
```

Plain Python stdlib `http.server` — no FastAPI, no external HTTP framework. Thread-safety via a module-level `_lock` + `_running` bool.

The API scanner router (`api/app/routers/scanner.py`) calls this after scan.py completes (phase 2 of the two-phase rescan).

## PANNs Audio Embedding — the DEFAULT similarity space (`app/embeddings.py`)

A pretrained **PANNs CNN14** audio embedding (2048-dim) per track → `track_vectors_embed`.
It captures genre/instrumentation/vocal character holistically and **decisively beat the
hand-crafted 60-dim DSP vector** in the owner A/B (see `prd/vector-tuning.md`); the API
now defaults `space=embed` for `/tracks/{id}/similar` and `/radio/next`.

- `build_embeddings(db, update_status)` is called at the end of `run_indexing()`
  (defensive try/except — a PANNs failure must not break core DSP indexing). Incremental:
  embeds only tracks whose `track_vectors_embed` row is missing or has a stale `file_mtime`.
- **GPU (host V100, "Tesla PG500-216")**: ~0.2s/track pipelined (CNN14 forward ~0.1–0.2s,
  decode overlapped on `EMBED_DECODE_WORKERS`=6 threads). Full library ~17 min. Falls back
  to CPU automatically if CUDA isn't visible (~4.5s/track, inference-bound). GPU and CPU
  embeddings are identical (cosine 1.000000 on a 60-track check) — no re-embed needed.
- GPU plumbing: host needs `nvidia-container-toolkit` (NVIDIA apt repo) + `nvidia-ctk runtime
  configure --runtime=docker`; compose reserves the GPU via `deploy.resources.reservations.devices`.
- torch is pinned to **`2.6.0` from the `cu124` index**: host driver 550 maxes at CUDA 12.4,
  and newer CUDA builds drop Volta (sm_70). `panns-inference` + `torchlibrosa` are installed
  `--no-deps` so they can't swap torch / pull matplotlib — matplotlib is stubbed
  in `embeddings.py` since panns imports pyplot only for unused plotting. The CNN14
  checkpoint + label csv are pre-fetched to `/root/panns_data` at image build.
- Manual full/incremental rebuild: `docker compose exec indexer python -m app.embeddings`.
- Similarity for this space is plain L2-normalized cosine — **no z-score, no weights**
  (done in the API's `load_embedding_matrix`, not here).

## Feature Vector: 60 Dimensions (DSP space — now dev-only fallback)

| Dims | Feature | Librosa call |
|---|---|---|
| 0–12 | MFCC mean | `mfcc.mean(axis=1)` |
| 13–25 | MFCC variance | `mfcc.var(axis=1)` |
| 26–37 | Chroma mean | `chroma_stft.mean(axis=1)` |
| 38–49 | Chroma variance | `chroma_stft.var(axis=1)` |
| 50 | Tempo | `librosa.beat.beat_track()` → `np.atleast_1d(tempo)[0]` |
| 51 | RMS mean | `rms.mean()` |
| 52 | RMS variance | `rms.var()` |
| 53 | Spectral centroid mean | `spectral_centroid.mean()` |
| 54–59 | Tonnetz mean | `librosa.feature.tonnetz(y=librosa.effects.harmonic(y))` |

Analysis window: first 60s of each file at 22050 Hz mono. `librosa.effects.harmonic(y)` applied before tonnetz to improve accuracy on percussive tracks.

Expanded from 38→60 dims via migration 0010 (breaking: track_vectors truncated, full re-index required).

## Database Tables

```
track_vectors      track_id (PK FK→tracks), feature_vector vector(60), file_mtime bigint
vector_norm_params id (always 1), means float[60], stds float[60], updated_at
track_map_coords   track_id (PK FK→tracks), x REAL, y REAL, cluster_id int, updated_at  (Music Map; written by mapping.py)
```

HNSW cosine index on `track_vectors(feature_vector)` — created in migration 0006. Currently unused at query time (API does brute-force numpy); forward-looking for when the library grows.

## Incremental Indexing

`run_indexing()` in `index.py`:
1. Fetches all tracks with their stored `file_mtime` (LEFT JOIN — null = not yet indexed)
2. Checks actual mtime on disk; skips files where stored mtime matches
3. Extracts features for stale/new files, upserts `TrackVector` row
4. After batch: recomputes `VectorNormParams` from all rows (z-score means/stds)

Vectors are stored **raw** (unnormalized). Normalization is applied at query time in the API.

## Music Map Atlas (`mapping.py`)

`build_map(db, full_refit)` projects the **2048-dim PANNs embedding** (`track_vectors_embed`, the default similarity space) to fixed 2-D coordinates and stores them in `track_map_coords` (migration 0013). Called automatically at the end of `run_indexing()` with `full_refit=False` (after `build_embeddings`, so the embed rows exist); the manual `POST /map/rebuild` runs it with `full_refit=True`. Rebased from the 60-dim DSP vector in the Map Embedding Rebase (Tier 1, 2026-06-18) so the atlas reflects the space that actually drives similarity.

- Preprocessing: **L2-normalize** the embeddings (so euclidean ≈ the cosine `/similar` uses), then **PCA-reduce to `PCA_DIMS=50`** before UMAP (speed/stability on 2048-dim). No z-score, no weights.
- **Full refit:** fit `PCA(50)` → `pca.transform` → `UMAP(n_neighbors=8, min_dist=0.1, n_components=2, metric="euclidean").fit_transform(...)` (n_neighbors tuned down from the default 15 to emphasize local sub-genre structure; seeded, so reversible on refit). Pickle **`{"pca": pca, "umap": reducer}`** to `MAP_MODEL_PATH` (default `/data/umap_model.pkl`, backed by the `indexer_data` docker volume) so the incremental path reduces new points through the same PCA basis.
- **Incremental:** load `{pca, umap}`; `pca.transform` the whole library (also feeds clustering), `reducer.transform()` only tracks missing from `track_map_coords` — frozen geography, cheap. Existing points keep their coords; only `cluster_id` is refreshed.
- Default `cluster_id`: compact deterministic k-means++ (`kmeans()`, 16 clusters) on the **PCA-reduced embedding** space. The API no longer mirrors this live (the `/map/clusters` recolor endpoint was removed); the map reads the stored `cluster_id` directly.
- **Query via the `TrackVectorEmbed` ORM model, not raw `text()` SQL** — pgvector deserializes the vector column to a list only through the ORM; raw SQL returns it as a string (same gotcha as `_recompute_norm_params`). `indexer/app/models.py` declares `TrackVectorEmbed` (`vector(2048)`).
- **`umap-learn 0.5.6` requires `scikit-learn < 1.7`** (it calls `check_array(force_all_finite=)`, removed in sklearn 1.7). `scikit-learn==1.5.2` is pinned in `requirements.txt` for this reason.

## Normalization (Query Side, in API)

`GET /tracks/{id}/similar` in `api/app/routers/tracks.py`:
1. Fetches `VectorNormParams` (means, stds)
2. Fetches all `TrackVector` rows
3. Normalizes: `(v - means) / stds` per dimension
4. L2-normalizes each normalized vector
5. Dot-product against the query track's normalized vector
6. Returns top-N by cosine similarity (brute-force numpy, not pgvector ANN)

Returns 404 if the query track has no vector yet.

## Gotchas

- **`indexer/app/models.py` must match the DB column dimension.** After migration 0010 changed `track_vectors.feature_vector` to `vector(60)`, the indexer model still declared `Vector(38)`. The pgvector Python client validates client-side before inserting, so every insert failed silently. Fix: update `models.py`, rebuild the indexer container. If you expand dimensions again, update both the migration AND `indexer/app/models.py`.
- `librosa` is a heavy import (scipy/scikit-learn). It is imported inside `index.py` only — never at API startup. Keep it this way.
- MFCC coefficient 0 tracks overall loudness and would dominate cosine similarity without normalization. Normalization is non-negotiable.
- WAV files sometimes have unreliable sample rates. Loading at `sr=22050` (fixed resample) avoids issues.
- `np.atleast_1d(tempo)[0]` needed for tempo extraction — librosa 0.10.x returns either a scalar or a 1-element array depending on the input.

## Docker

```dockerfile
FROM python:3.12-slim
RUN apt-get install -y libsndfile1 ffmpeg gcc
```

- `libsndfile1` required by librosa for WAV/FLAC decoding
- `ffmpeg` required for MP3/M4A decoding via soundfile backend
- Music volume mounted read-only at `/music` (indexer only reads files)
- Shares the same PostgreSQL database as the API container

## Development

```bash
# Trigger indexing manually
curl -X POST http://localhost:8001/index

# Check status
curl http://localhost:8001/status | jq .

# Or via the web UI: user menu → Rescan Library (triggers both phases)
```
