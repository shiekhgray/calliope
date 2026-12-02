import numpy as np
from collections import Counter
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy import text, delete
from sqlalchemy.orm import Session

from app.auth import get_current_user
from app.database import get_db
from app import models
from app.similarity import load_embedding_matrix, load_track_embeddings

router = APIRouter(prefix="/playlists", tags=["playlists"])

# ---------------------------------------------------------------------------
# Permission helpers
# ---------------------------------------------------------------------------

def can_edit(user: models.User, playlist: models.Playlist) -> bool:
    if user.id == playlist.owner_id:
        return True
    if playlist.edit_mode == "everyone":
        return True
    editor_ids = [e.id for e in playlist.editors]
    if playlist.edit_mode == "users" and user.id in editor_ids:
        return True
    return False


def can_view(user: models.User, playlist: models.Playlist) -> bool:
    if playlist.view_mode == "everyone":
        return True
    if user.id == playlist.owner_id:
        return True
    viewer_ids = [v.id for v in playlist.viewers]
    if playlist.view_mode == "users" and user.id in viewer_ids:
        return True
    return can_edit(user, playlist)


# ---------------------------------------------------------------------------
# Serialization helpers
# ---------------------------------------------------------------------------

def _playlist_summary(pl: models.Playlist) -> dict:
    return {
        "id": pl.id,
        "title": pl.title,
        "description": pl.description,
        "owner_id": pl.owner_id,
        "created_at": pl.created_at,
        "view_mode": pl.view_mode,
        "edit_mode": pl.edit_mode,
        "viewer_ids": [v.id for v in pl.viewers],
        "editor_ids": [e.id for e in pl.editors],
    }


def _playlist_detail(pl: models.Playlist) -> dict:
    d = _playlist_summary(pl)
    d["entries"] = [
        {
            "id": e.id,
            "position": e.position,
            "track": {
                "id": e.track.id,
                "title": e.track.title,
                "track_number": e.track.track_number,
                "duration_ms": e.track.duration_ms,
                "bitrate_kbps": e.track.bitrate_kbps,
                "format": e.track.format,
                "album_id": e.track.album_id,
                "album_title": e.track.album.title,
                "artist_id": e.track.album.artist_id,
                "artist_name": e.track.album.artist.name,
            },
        }
        for e in pl.entries
    ]
    return d


def _quintessential_art_tracks(
    pl: models.Playlist, db: Session, n: int = 4
) -> list:
    entries = pl.entries
    track_ids = [e.track_id for e in entries]
    if not track_ids:
        return []

    vectors = load_track_embeddings(db, track_ids)

    art_map = {}
    for entry in entries:
        t = entry.track
        cap = t.album.cover_art_path if t.album else None
        artist_id = t.album.artist_id if t.album else None
        art_map[t.id] = (t.album_id, artist_id, cap)

    ranked_ids = []
    if vectors:
        vids = list(vectors.keys())
        matrix = np.array([vectors[tid] for tid in vids], dtype=np.float32)

        centroid = matrix.mean(axis=0)
        c_norm = np.linalg.norm(centroid)
        if c_norm > 0:
            centroid /= c_norm

        sims = matrix @ centroid
        order = np.argsort(sims)[::-1]
        ranked_ids = [vids[i] for i in order]

    unvectorized = [tid for tid in track_ids if tid not in vectors]
    candidate_ids = ranked_ids + unvectorized

    # Pass 1: one album per artist for maximum diversity
    selected = []
    seen_artists = set()
    for tid in candidate_ids:
        if len(selected) >= n:
            break
        album_id, artist_id, cap = art_map.get(tid, (None, None, None))
        if not cap or artist_id in seen_artists:
            continue
        seen_artists.add(artist_id)
        selected.append({"track_id": tid, "album_id": album_id, "cover_art_path": cap})

    # Pass 2: fill remaining slots with unique albums (allows a second album per artist)
    if len(selected) < n:
        seen_albums = {s["album_id"] for s in selected}
        for tid in candidate_ids:
            if len(selected) >= n:
                break
            album_id, artist_id, cap = art_map.get(tid, (None, None, None))
            if not cap or album_id in seen_albums:
                continue
            seen_albums.add(album_id)
            selected.append({"track_id": tid, "album_id": album_id, "cover_art_path": cap})

    return selected


def _playlist_card(pl: models.Playlist, db: Session) -> dict:
    d = _playlist_summary(pl)
    d["track_count"] = len(pl.entries)
    d["art_tracks"] = _quintessential_art_tracks(pl, db)
    d["preview_tracks"] = [e.track.title for e in pl.entries[:3]]
    genre_counter: Counter = Counter()
    for entry in pl.entries:
        for genre in entry.track.genres:
            genre_counter[genre.name] += 1
    d["top_genres"] = [name for name, _ in genre_counter.most_common(4)]
    return d


# ---------------------------------------------------------------------------
# Pydantic models
# ---------------------------------------------------------------------------

class PlaylistCreate(BaseModel):
    title: str
    description: str | None = None
    view_mode: str = "everyone"
    edit_mode: str = "owner"
    viewer_ids: list[int] = []
    editor_ids: list[int] = []


class PlaylistUpdate(BaseModel):
    title: str | None = None
    description: str | None = None
    view_mode: str | None = None
    edit_mode: str | None = None
    viewer_ids: list[int] | None = None
    editor_ids: list[int] | None = None


class TrackAdd(BaseModel):
    track_id: int


class ReorderBody(BaseModel):
    track_ids: list[int]


# ---------------------------------------------------------------------------
# Helper: sync viewer/editor membership lists
# ---------------------------------------------------------------------------

def _sync_viewers(db: Session, playlist: models.Playlist, user_ids: list[int]) -> None:
    db.execute(
        delete(models.playlist_viewers).where(
            models.playlist_viewers.c.playlist_id == playlist.id
        )
    )
    for uid in user_ids:
        db.execute(
            models.playlist_viewers.insert().values(playlist_id=playlist.id, user_id=uid)
        )


def _sync_editors(db: Session, playlist: models.Playlist, user_ids: list[int]) -> None:
    db.execute(
        delete(models.playlist_editors).where(
            models.playlist_editors.c.playlist_id == playlist.id
        )
    )
    for uid in user_ids:
        db.execute(
            models.playlist_editors.insert().values(playlist_id=playlist.id, user_id=uid)
        )


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------

@router.get("")
def list_playlists(
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    all_playlists = db.query(models.Playlist).order_by(models.Playlist.created_at).all()
    return [_playlist_card(pl, db) for pl in all_playlists if can_view(current_user, pl)]


@router.get("/{playlist_id}")
def get_playlist(
    playlist_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    pl = db.get(models.Playlist, playlist_id)
    if not pl:
        raise HTTPException(status_code=404)
    if not can_view(current_user, pl):
        raise HTTPException(status_code=403)
    return _playlist_detail(pl)


@router.post("", status_code=201)
def create_playlist(
    body: PlaylistCreate,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    pl = models.Playlist(
        owner_id=current_user.id,
        title=body.title,
        description=body.description,
        view_mode=body.view_mode,
        edit_mode=body.edit_mode,
    )
    db.add(pl)
    db.flush()  # get pl.id before inserting association rows

    if body.viewer_ids:
        _sync_viewers(db, pl, body.viewer_ids)
    if body.editor_ids:
        _sync_editors(db, pl, body.editor_ids)

    db.commit()
    db.refresh(pl)
    return _playlist_summary(pl)


@router.put("/{playlist_id}")
def update_playlist(
    playlist_id: int,
    body: PlaylistUpdate,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    pl = db.get(models.Playlist, playlist_id)
    if not pl:
        raise HTTPException(status_code=404)
    if not can_edit(current_user, pl):
        raise HTTPException(status_code=403)

    # Any editor can update title/description
    if body.title is not None:
        pl.title = body.title
    if body.description is not None:
        pl.description = body.description

    # Only owner can update permission fields
    if current_user.id == pl.owner_id:
        if body.view_mode is not None:
            pl.view_mode = body.view_mode
        if body.edit_mode is not None:
            pl.edit_mode = body.edit_mode
        if body.viewer_ids is not None:
            _sync_viewers(db, pl, body.viewer_ids)
        if body.editor_ids is not None:
            _sync_editors(db, pl, body.editor_ids)

    db.commit()
    db.refresh(pl)
    return _playlist_summary(pl)


@router.delete("/{playlist_id}", status_code=204)
def delete_playlist(
    playlist_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    pl = db.get(models.Playlist, playlist_id)
    if not pl:
        raise HTTPException(status_code=404)
    if current_user.id != pl.owner_id:
        raise HTTPException(status_code=403)
    db.delete(pl)
    db.commit()


@router.post("/{playlist_id}/tracks", status_code=201)
def add_track(
    playlist_id: int,
    body: TrackAdd,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    pl = db.get(models.Playlist, playlist_id)
    if not pl:
        raise HTTPException(status_code=404)
    if not can_edit(current_user, pl):
        raise HTTPException(status_code=403)
    max_pos = max((e.position for e in pl.entries), default=-1)
    entry = models.PlaylistTrack(
        playlist_id=playlist_id, track_id=body.track_id, position=max_pos + 1
    )
    db.add(entry)
    db.commit()
    db.refresh(entry)
    return entry


@router.delete("/{playlist_id}/tracks/{track_id}", status_code=204)
def remove_track(
    playlist_id: int,
    track_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    pl = db.get(models.Playlist, playlist_id)
    if not pl:
        raise HTTPException(status_code=404)
    if not can_edit(current_user, pl):
        raise HTTPException(status_code=403)
    entry = (
        db.query(models.PlaylistTrack)
        .filter_by(playlist_id=playlist_id, track_id=track_id)
        .first()
    )
    if not entry:
        raise HTTPException(status_code=404)
    db.delete(entry)
    db.commit()


@router.put("/{playlist_id}/tracks/reorder")
def reorder_tracks(
    playlist_id: int,
    body: ReorderBody,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    pl = db.get(models.Playlist, playlist_id)
    if not pl:
        raise HTTPException(status_code=404)
    if not can_edit(current_user, pl):
        raise HTTPException(status_code=403)
    entries = {e.track_id: e for e in db.query(models.PlaylistTrack).filter_by(playlist_id=playlist_id).all()}
    for pos, tid in enumerate(body.track_ids):
        if tid in entries:
            entries[tid].position = pos
    db.commit()
    return {"ok": True}


@router.get("/{playlist_id}/similar")
def similar_to_playlist(
    playlist_id: int,
    limit: int = Query(default=10, ge=1, le=100),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    # 1. Fetch the playlist
    pl = db.get(models.Playlist, playlist_id)
    if not pl:
        raise HTTPException(status_code=404)
    if not can_view(current_user, pl):
        raise HTTPException(status_code=403)

    # 2. All track_ids ordered by position; seed pool = last min(10, len) entries
    ordered_track_ids = [e.track_id for e in pl.entries]  # already ordered by position
    if not ordered_track_ids:
        return []
    seed_pool = ordered_track_ids[-min(10, len(ordered_track_ids)):]

    # 3. Seed pool is empty → already handled above (ordered_track_ids empty check)

    # 4. Seed embeddings (L2-normalized); duplicates in the seed pool count twice
    vec_map = load_track_embeddings(db, set(seed_pool))
    seed_vectors = [vec_map[tid] for tid in seed_pool if tid in vec_map]

    # 5. Fewer than 2 vectors → return []
    if len(seed_vectors) < 2:
        return []

    # 6. L2-normalized centroid of the seeds
    centroid = np.mean(np.stack(seed_vectors, axis=0), axis=0)
    centroid_norm = np.linalg.norm(centroid)
    if centroid_norm == 0:
        centroid_norm = 1.0
    centroid /= centroid_norm

    # 7. Cosine similarity of every embedded track to the centroid
    ids, matrix = load_embedding_matrix(db)
    if ids is None:
        return []
    sims = matrix @ centroid

    # Exclude tracks already in the playlist
    playlist_track_set = set(ordered_track_ids)
    for i, tid in enumerate(ids):
        if tid in playlist_track_set:
            sims[i] = -2.0

    # Take top limit*3 then slice to limit
    fetch_count = min(limit * 3, len(sims))
    top_idx = np.argpartition(sims, -fetch_count)[-fetch_count:]
    top_idx = top_idx[np.argsort(sims[top_idx])[::-1]]
    top_ids = ids[top_idx].tolist()[:limit]

    if not top_ids:
        return []

    # 13. Fetch track details with joins
    rows = db.execute(
        text("""
            SELECT t.id, t.title, t.track_number, t.duration_ms, t.file_path,
                   t.format, t.play_count, t.album_id,
                   al.title AS album_title, ar.id AS artist_id, ar.name AS artist_name
            FROM tracks t
            JOIN albums al ON al.id = t.album_id
            JOIN artists ar ON ar.id = al.artist_id
            WHERE t.id = ANY(:ids)
        """),
        {"ids": top_ids},
    ).fetchall()

    track_map = {row.id: dict(row._mapping) for row in rows}
    return [track_map[tid] for tid in top_ids if tid in track_map]
