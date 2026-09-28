"""myspot FastAPI app.

Run with:
    python -m backend.app           # one-shot startup
    uvicorn backend.app:app --reload --host 127.0.0.1 --port 7777
"""
import asyncio
import csv
import json
import os
import re
import threading
from collections import defaultdict
from datetime import datetime
from pathlib import Path  # noqa

import httpx
from fastapi import FastAPI, HTTPException, Query, Request, Body, UploadFile, File
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles

from . import config
from .config import (
    HOST, PORT, FRONTEND_DIR, GENS_DIR, ASSETS_DIR, SUNO_LIBRARY, EXPORTS_DIR,
    DATA_DIR, secret_source, reload_env,
)

from .db import init_db
from .library import full_reindex
from .sunometa_db import SunoMetaDB
from .ai import (
    tool_status,
    generate_image as ai_generate_image,
    enhance_prompt as ai_enhance_prompt,
    animate_image as ai_animate_image,
    auto_text_model, auto_image_tool, auto_video_tool,
)
from .ai.queue import queue as job_queue
from .ai.queue import build_default_prompt
from .ai import inspire as inspire_mod
from .render import render_slideshow, render_lyric_video, have_ffmpeg
from .radio import (
    build_weekday_morning_show,
    build_daypart_show,
    get_live_station_state,
    list_radio_shows,
    load_radio_show,
    load_weekday_morning_show,
    DAYPARTS,
    RADIO_SHOWS_DIR,
)
from .radio_stream import live_mp3_stream_generator, get_stream_metadata


app = FastAPI(title="myspot", version="0.1.0")
_db_lock = threading.Lock()
_conn = init_db()

# Module-level SunoMetaDB for Suno handle lookups (channels → profile links)
_suno_meta = SunoMetaDB()
_suno_meta.load()

# Allow the static frontend (deployed e.g. on Netlify) to call this backend
# when it's exposed via Cloudflare Tunnel / Fly.io / etc. Same-origin local
# dev still works because BASE = "" in the frontend.
#
# allow_origin_regex covers the moving-target tunnel hostnames; allow_origins
# pins specific Netlify subdomains. Adjust both for your own deployments.
app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "https://myspot-web.netlify.app",
    ],
    allow_origin_regex=(
        r"^https://("
        r"[a-z0-9-]+\.trycloudflare\.com|"     # Cloudflare Quick Tunnels
        r"deploy-preview-\d+--myspot-web\.netlify\.app|"  # Netlify deploy previews
        r"[a-z0-9-]+--myspot-web\.netlify\.app"           # Netlify branch deploys
        r")$"
    ),
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)


def _row(r):
    return dict(r) if r is not None else None


def _rows(rs):
    return [dict(r) for r in rs]


# Add CORS on the extension endpoints since Chrome extensions call from a
# different origin. Browsers send the Origin header for fetch from MV3
# service workers; we echo it back permissively for localhost-only deployments.
@app.middleware("http")
async def _ext_cors(request, call_next):
    response = await call_next(request)
    if request.url.path.startswith("/api/extension/"):
        response.headers["Access-Control-Allow-Origin"] = "*"
        response.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
        response.headers["Access-Control-Allow-Headers"] = "Content-Type"
    return response


@app.options("/api/extension/{rest:path}")
async def _ext_options(rest: str):
    return JSONResponse({}, headers={
        "Access-Control-Allow-Origin": "*",
        "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
        "Access-Control-Allow-Headers": "Content-Type",
    })


def _safe_path(p: str | None) -> str | None:
    if not p:
        return None
    return str(p).replace("\\", "/")


def _norm_path(p: str | None) -> str:
    return str(p or "").replace("\\", "/")


_LIVE_BOARDS_DIR = EXPORTS_DIR / "live_video_boards"


def _read_live_board_index() -> list[dict]:
    index_path = _LIVE_BOARDS_DIR / "index.csv"
    if not index_path.exists():
        return []
    with index_path.open("r", encoding="utf-8-sig", newline="") as f:
        rows = list(csv.DictReader(f))
    out = []
    for row in rows:
        prompt_pack = Path(row.get("PromptPack") or "")
        board_id = prompt_pack.parent.name if prompt_pack.parent.name else ""
        if not board_id:
            continue
        out.append({
            "id": board_id,
            "title": row.get("Title") or board_id,
            "variants": int(row.get("Variants") or 0),
            "audio": _safe_path(row.get("Audio")),
            "lyrics": _safe_path(row.get("Lyrics")),
            "cover": _safe_path(row.get("Cover")),
            "prompt_pack": _safe_path(row.get("PromptPack")),
        })
    return out


def _live_board_dir(board_id: str) -> Path:
    if not board_id:
        raise HTTPException(404, "board not found")
    base = _LIVE_BOARDS_DIR.resolve()
    candidate = (_LIVE_BOARDS_DIR / board_id).resolve()
    try:
        candidate.relative_to(base)
    except ValueError:
        raise HTTPException(400, "invalid board id")
    if not candidate.is_dir():
        raise HTTPException(404, "board not found")
    return candidate


def _section(lines: list[str], name: str) -> list[str]:
    start = None
    heading = f"## {name}".lower()
    for i, line in enumerate(lines):
        if line.strip().lower() == heading:
            start = i + 1
            break
    if start is None:
        return []
    end = len(lines)
    for i in range(start, len(lines)):
        if lines[i].startswith("## "):
            end = i
            break
    return [l.rstrip() for l in lines[start:end]]


def _parse_live_board_markdown(path: Path) -> dict:
    text = path.read_text(encoding="utf-8")
    lines = text.splitlines()

    def bullet_map(section_name: str) -> dict:
        data = {}
        for line in _section(lines, section_name):
            m = re.match(r"^-\s*([^:]+):\s*(.*)$", line.strip())
            if m:
                data[m.group(1).strip().lower().replace(" ", "_")] = m.group(2).strip()
        return data

    refs = []
    for line in _section(lines, "Reference Album Art"):
        if line.strip().startswith("- "):
            refs.append(line.strip()[2:].strip())

    anchors = []
    for line in _section(lines, "Lyric / Moment Anchors"):
        m = re.match(r"^\d+\.\s*(.*)$", line.strip())
        if m:
            anchors.append(m.group(1).strip())

    contact_lines = [l for l in _section(lines, "9-Grid Contact Sheet Prompt") if l.strip()]
    keyframe_lines = [l for l in _section(lines, "Individual 16:9 Keyframe Template") if l.strip()]
    motion_lines = [l.strip()[2:].strip() for l in _section(lines, "Video Motion Notes") if l.strip().startswith("- ")]

    panels = []
    for line in contact_lines:
        m = re.match(r"^(\d+)\.\s*(.*)$", line.strip())
        if m:
            panels.append({"n": int(m.group(1)), "prompt": m.group(2).strip()})

    performance = "\n".join(l for l in _section(lines, "Live Performance Niche") if l.strip()).strip()
    return {
        "markdown": text,
        "source": bullet_map("Source"),
        "reference_art": [_safe_path(r) for r in refs],
        "performance": performance,
        "anchors": anchors,
        "contact_prompt": "\n".join(contact_lines).strip(),
        "keyframe_template": "\n".join(keyframe_lines).strip(),
        "panels": panels,
        "motion_notes": motion_lines,
    }


def _find_live_board_song(board: dict, select_cols: str = "*"):
    audio_path = _norm_path(board.get("audio"))
    row = _conn.execute(
        f"SELECT {select_cols} FROM songs WHERE mp3_path=? OR wav_path=? LIMIT 1",
        (audio_path, audio_path),
    ).fetchone()
    if row:
        return row

    title = (board.get("title") or "").strip()
    if not title:
        return None
    return _conn.execute(
        f"""SELECT {select_cols} FROM songs
            WHERE lower(title)=lower(?) OR lower(base_title)=lower(?)
            ORDER BY version ASC, id ASC LIMIT 1""",
        (title, title),
    ).fetchone()


def canonical_account(name: str) -> str:
    """Return the display-canonical form of a raw folder/account name.
    Strips sunosync_ prefix and trailing date suffixes like _2026_April_17."""
    name = re.sub(r"^sunosync_?", "", name)
    name = re.sub(r"_\d{4}_[A-Za-z]+_\d{1,2}$", "", name)
    return name or "main"


def _expand_account(account: str) -> list[str]:
    """Return all raw account names from the DB that share the same canonical name."""
    cn = canonical_account(account)
    all_accounts = [r[0] for r in _conn.execute("SELECT DISTINCT account FROM songs")]
    matched = [a for a in all_accounts if canonical_account(a) == cn]
    return matched or [account]


# ----------------------------- Channels -----------------------------

@app.get("/api/channels")
def list_channels():
    rows = _conn.execute(
        "SELECT account, COUNT(*) AS song_count FROM songs GROUP BY account"
    ).fetchall()
    grouped: dict[str, int] = defaultdict(int)
    # Collect all raw account names per canonical name for handle lookup
    raw_accounts: dict[str, list[str]] = defaultdict(list)
    for r in rows:
        cn = canonical_account(r["account"])
        grouped[cn] += r["song_count"]
        raw_accounts[cn].append(r["account"])

    # Load display names from channel_settings
    display_names: dict[str, str] = {}
    try:
        for r in _conn.execute("SELECT account, display_name FROM channel_settings"):
            if r["display_name"]:
                display_names[r["account"]] = r["display_name"]
    except Exception:
        pass  # table may not exist yet on first run

    result = []
    for k, v in grouped.items():
        if k in ("main", "sunosync", ""):
            continue
        # Find the best Suno handle and avatar for this canonical channel
        handle = None
        avatar_url = None
        for raw in raw_accounts[k]:
            if not handle:
                handle = _suno_meta.handle_for_account(raw)
            if not avatar_url:
                avatar_url = _suno_meta.avatar_for_account(raw)
            if handle and avatar_url:
                break

        # Fallback: check metadata from song samples if not found by account name
        if not handle or not avatar_url:
            matched_raws = raw_accounts[k]
            if matched_raws:
                placeholders = ",".join("?" * len(matched_raws))
                song_samples = _conn.execute(
                    f"SELECT suno_id FROM songs WHERE account IN ({placeholders}) AND suno_id IS NOT NULL LIMIT 20",
                    matched_raws,
                ).fetchall()
                for s in song_samples:
                    meta = _suno_meta.lookup(s["suno_id"])
                    if meta:
                        if not handle and meta.get("suno_handle"):
                            handle = meta["suno_handle"]
                        if not avatar_url and meta.get("avatar_image_url"):
                            avatar_url = meta["avatar_image_url"]
                        if handle and avatar_url:
                            break

        entry = {
            "account": k,
            "song_count": v,
            "suno_handle": handle,
            "avatar_url": avatar_url,
            "display_name": display_names.get(k),
        }
        result.append(entry)
    return sorted(result, key=lambda x: -x["song_count"])


@app.put("/api/channels/{account}/name")
def rename_channel(account: str, body: dict = Body(...)):
    cn = canonical_account(account)
    display_name = (body.get("display_name") or "").strip() or None
    with _db_lock:
        _conn.execute(
            "CREATE TABLE IF NOT EXISTS channel_settings (account TEXT PRIMARY KEY, display_name TEXT)"
        )
        _conn.execute(
            "INSERT INTO channel_settings(account, display_name) VALUES(?, ?) "
            "ON CONFLICT(account) DO UPDATE SET display_name = excluded.display_name",
            (cn, display_name),
        )
    return {"ok": True, "account": cn, "display_name": display_name}



# ----------------------------- Songs --------------------------------

@app.get("/api/songs")
def list_songs(
    account: str | None = None,
    q: str | None = None,
    tag: str | None = None,
    has_video: bool | None = None,
    playlist_id: int | None = None,
    limit: int = Query(60, ge=1, le=500),
    offset: int = Query(0, ge=0),
    sort: str = Query("recent", regex="^(recent|title|version|popular|liked|gens|recent_played|playlist_order|random|oldest|least_played)$"),
    dir: str = Query("desc", regex="^(asc|desc)$"),
):
    if hasattr(sort, "default"): sort = sort.default
    if hasattr(dir, "default"): dir = dir.default
    if hasattr(limit, "default"): limit = limit.default
    if hasattr(offset, "default"): offset = offset.default

    where = []
    args: list = []
    if playlist_id is not None:
        where.append("s.id IN (SELECT song_id FROM playlist_songs WHERE playlist_id = ?)")
        args.append(playlist_id)
    if account:
        raw_accounts = _expand_account(account)
        placeholders = ",".join("?" * len(raw_accounts))
        where.append(f"s.account IN ({placeholders})")
        args.extend(raw_accounts)
    if q:
        # Match title/base_title/genre LIKE OR lyric FTS, dedupe via UNION-via-subquery
        where.append(
            "(s.title LIKE ? OR s.base_title LIKE ? OR s.genre LIKE ? "
            "OR s.id IN (SELECT song_id FROM lyric_fts WHERE lyric_fts MATCH ?))"
        )
        like = f"%{q}%"
        args.extend([like, like, like, _fts_query(q)])
    if tag:
        clause, params = _tag_clause(tag)
        if clause:
            where.append(clause)
            args.extend(params)
    if has_video is not None:
        video_sql = (
            "(s.video_path IS NOT NULL OR EXISTS("
            "SELECT 1 FROM gens g WHERE g.song_id = s.id AND g.status='completed' "
            "AND (g.kind='video' OR g.file_path LIKE '%.mp4' OR g.file_path LIKE '%.webm')))"
        )
        if has_video:
            where.append(video_sql)
        else:
            where.append(f"NOT {video_sql}")

    D, A = ("DESC", "ASC") if dir == "desc" else ("ASC", "DESC")
    p_id_int = int(playlist_id or 0)
    order = {
        # Sort by when Suno actually made the track. s.id is only insertion
        # order, so a re-index reshuffles "recent" into meaningless order.
        "recent":         f"s.suno_date {D} NULLS LAST, s.id {D}",
        "title":          f"s.base_title {D}, s.version {D}",
        "version":        f"s.version {D}, s.id {D}",
        "popular":        f"s.suno_play_count {D} NULLS LAST, s.id {D}",
        "liked":          f"s.suno_upvote_count {D} NULLS LAST, s.id {D}",
        "gens":           f"gens_count {D}, s.id {D}",
        "recent_played":  f"last_played_at {D} NULLS LAST, s.id {D}",
        "playlist_order": f"COALESCE((SELECT ps.idx FROM playlist_songs ps WHERE ps.playlist_id = {p_id_int} AND ps.song_id = s.id), 999999) {A}, s.id {D}",
        "random":         "RANDOM()",
        "oldest":         f"s.suno_date {A} NULLS LAST, s.id {A}",
        "least_played":   f"COALESCE(s.suno_play_count, 0) {A}, s.id {A}",
    }[sort]

    sql = f"""
        SELECT s.id, s.title, s.base_title, s.version, s.account, s.genre, s.bpm,
               s.duration, s.suno_date, s.jpg_path, s.video_path, s.suno_id IS NOT NULL AS has_cache,
               s.mp3_path IS NULL AND s.video_path IS NOT NULL AS video_only,
               (s.video_path IS NOT NULL OR EXISTS(
                   SELECT 1 FROM gens g WHERE g.song_id = s.id AND g.status='completed'
                   AND (g.kind='video' OR g.file_path LIKE '%.mp4' OR g.file_path LIKE '%.webm')
               )) AS has_video,
               s.liked, s.suno_play_count, s.suno_upvote_count, s.suno_is_liked,
               s.suno_model, s.suno_style,
               (SELECT COUNT(*) FROM lyric_lines ll WHERE ll.song_id = s.id) AS lyric_count,
               (SELECT COUNT(*) FROM play_history ph WHERE ph.song_id = s.id) AS play_count,
               (SELECT MAX(played_at) FROM play_history ph WHERE ph.song_id = s.id) AS last_played_at,
               (SELECT COUNT(*) FROM gens g WHERE g.song_id = s.id AND g.status='completed') AS gens_count
        FROM songs s
        {"WHERE " + " AND ".join(where) if where else ""}
        ORDER BY {order}
        LIMIT ? OFFSET ?
    """
    args.extend([limit, offset])
    rows = _conn.execute(sql, args).fetchall()

    count_sql = f"SELECT COUNT(*) FROM songs s {'WHERE ' + ' AND '.join(where) if where else ''}"
    total = _conn.execute(count_sql, args[:-2] if where else []).fetchone()[0]

    return {"items": _rows(rows), "total": total, "limit": limit, "offset": offset}


# Smart-playlist tag definitions. Each is a list of LIKE patterns matched
# against song.title (case-insensitive via SQLite LIKE default). Patterns are
# ORed together; a song matches a tag if any pattern hits.
#
# Patterns use SQLite LIKE wildcards (% = any). We bracket key words with
# spaces / parens / brackets / dashes so a song like "Live at Madison" hits
# but "Olive Branch" does not. All patterns are lowercase to leverage LIKE's
# default ASCII case-insensitivity in SQLite.
_TAG_PATTERNS = {
    "live": [
        "% live %", "% live", "live %",        # word boundaries around "live"
        "%(live%)%", "%[live%]%",                # "(live)", "[live]"
        "% live at %", "% live in %", "% live from %",
        "%concert%", "%performance%",
    ],
    "remix":        ["%remix%", "%(remix)%", "%(rmx)%"],
    "instrumental": ["%instrumental%", "%(instrumental)%", "%(inst)%"],
    "cover":        ["% cover %", "% cover", "%(cover)%", "%covered by%"],
    "remastered":   ["%remaster%", "%(remaster%)%"],
}


def _tag_clause(tag: str):
    """Return (sql_clause, params) for a smart-playlist tag, or (None, []) if
    the tag isn't known. The clause filters by title only — using lyrics or
    genre would surface too many false positives (e.g. lyrics mentioning
    'live' on songs that are studio recordings)."""
    pats = _TAG_PATTERNS.get(tag.lower())
    if not pats:
        return (None, [])
    placeholders = " OR ".join(["LOWER(s.title) LIKE ?"] * len(pats))
    return (f"({placeholders})", [p.lower() for p in pats])


@app.get("/api/smart-tags")
def smart_tag_counts():
    """Return per-tag counts so the side drawer can show how many songs each
    smart playlist contains."""
    out = []
    for name in _TAG_PATTERNS:
        clause, params = _tag_clause(name)
        if not clause:
            continue
        n = _conn.execute(
            f"SELECT COUNT(*) FROM songs s WHERE {clause}", params
        ).fetchone()[0]
        out.append({"tag": name, "n": n})
    out.sort(key=lambda r: -r["n"])
    return out


# ----------------------------- Playlists ----------------------------

def _ensure_monthly_playlist(conn, ym_str: str | None = None) -> int:
    """Ensure a monthly playlist named YYYY_MM (e.g. '2026_09') exists.
    Tracks are only added to it when played or directly added by the user."""
    if not ym_str:
        ym_str = datetime.now().strftime("%Y_%m")
    
    with _db_lock:
        row = conn.execute("SELECT id FROM playlists WHERE name = ?", (ym_str,)).fetchone()
        if not row:
            try:
                cur = conn.execute("INSERT INTO playlists (name) VALUES (?)", (ym_str,))
                playlist_id = cur.lastrowid
            except Exception:
                row2 = conn.execute("SELECT id FROM playlists WHERE name = ?", (ym_str,)).fetchone()
                playlist_id = row2["id"] if row2 else None
        else:
            playlist_id = row["id"]
        return playlist_id


@app.get("/api/playlists")
def list_playlists():
    _ensure_monthly_playlist(_conn)
    rows = _conn.execute(
        """SELECT p.id, p.name, p.created_at,
                  COUNT(ps.song_id) AS song_count,
                  (SELECT ps2.song_id FROM playlist_songs ps2 WHERE ps2.playlist_id = p.id ORDER BY ps2.idx ASC LIMIT 1) AS cover_song_id
           FROM playlists p
           LEFT JOIN playlist_songs ps ON ps.playlist_id = p.id
           GROUP BY p.id
           ORDER BY p.name COLLATE NOCASE ASC"""
    ).fetchall()
    return _rows(rows)


@app.post("/api/playlists/generate-monthly")
def generate_monthly_playlists(payload: dict = Body({})):
    """Generate monthly playlist shells for all months (or current month)."""
    all_months = payload.get("all_months", False)
    if all_months:
        rows = _conn.execute(
            """SELECT DISTINCT SUBSTR(played_at, 1, 7) AS ym
               FROM play_history
               WHERE played_at IS NOT NULL AND LENGTH(played_at) >= 7
               ORDER BY ym ASC"""
        ).fetchall()
        created = []
        for r in rows:
            ym = r["ym"]
            if ym and re.match(r"^\d{4}-\d{2}$", ym):
                ym_formatted = ym.replace("-", "_")
                pid = _ensure_monthly_playlist(_conn, ym_formatted)
                created.append(ym_formatted)
        return {"ok": True, "playlists": created}
    else:
        ym_formatted = datetime.now().strftime("%Y_%m")
        pid = _ensure_monthly_playlist(_conn, ym_formatted)
        return {"ok": True, "playlist": ym_formatted, "id": pid}


@app.post("/api/playlists")
def create_playlist(payload: dict = Body(...)):
    name = (payload.get("name") or "").strip()
    if not name:
        raise HTTPException(400, "Playlist name cannot be empty")
    with _db_lock:
        try:
            cur = _conn.execute("INSERT INTO playlists (name) VALUES (?)", (name,))
            playlist_id = cur.lastrowid
        except Exception as e:
            if "UNIQUE" in str(e).upper():
                raise HTTPException(400, f"A playlist named '{name}' already exists")
            raise HTTPException(500, f"Could not create playlist: {e}")
    row = _conn.execute("SELECT id, name, created_at FROM playlists WHERE id = ?", (playlist_id,)).fetchone()
    d = dict(row)
    d["song_count"] = 0
    d["cover_song_id"] = None
    return d


@app.get("/api/playlists/{playlist_id}")
def get_playlist(playlist_id: int):
    p = _conn.execute("SELECT id, name, created_at FROM playlists WHERE id = ?", (playlist_id,)).fetchone()
    if not p:
        raise HTTPException(404, "Playlist not found")
    count = _conn.execute("SELECT COUNT(*) FROM playlist_songs WHERE playlist_id = ?", (playlist_id,)).fetchone()[0]
    d = dict(p)
    d["song_count"] = count
    return d


@app.post("/api/playlists/{playlist_id}/songs")
def add_song_to_playlist(playlist_id: int, payload: dict = Body(...)):
    p = _conn.execute("SELECT id, name FROM playlists WHERE id = ?", (playlist_id,)).fetchone()
    if not p:
        raise HTTPException(404, "Playlist not found")
    
    song_ids = payload.get("song_ids")
    if song_ids is None and "song_id" in payload:
        song_ids = [payload["song_id"]]
    if not song_ids:
        raise HTTPException(400, "No song_id provided")

    with _db_lock:
        max_idx_row = _conn.execute("SELECT MAX(idx) FROM playlist_songs WHERE playlist_id = ?", (playlist_id,)).fetchone()
        next_idx = (max_idx_row[0] + 1) if (max_idx_row and max_idx_row[0] is not None) else 0
        added = 0
        for sid in song_ids:
            try:
                _conn.execute(
                    "INSERT INTO playlist_songs (playlist_id, song_id, idx) VALUES (?, ?, ?)",
                    (playlist_id, sid, next_idx)
                )
                next_idx += 1
                added += 1
            except Exception:
                pass  # already in playlist or invalid id

    count = _conn.execute("SELECT COUNT(*) FROM playlist_songs WHERE playlist_id = ?", (playlist_id,)).fetchone()[0]
    return {"playlist_id": playlist_id, "playlist_name": p["name"], "added": added, "total": count}


@app.delete("/api/playlists/{playlist_id}/songs/{song_id}")
def remove_song_from_playlist(playlist_id: int, song_id: int):
    with _db_lock:
        _conn.execute("DELETE FROM playlist_songs WHERE playlist_id = ? AND song_id = ?", (playlist_id, song_id))
    count = _conn.execute("SELECT COUNT(*) FROM playlist_songs WHERE playlist_id = ?", (playlist_id,)).fetchone()[0]
    return {"ok": True, "playlist_id": playlist_id, "song_id": song_id, "total": count}


@app.patch("/api/playlists/{playlist_id}")
def rename_playlist(playlist_id: int, payload: dict = Body(...)):
    name = (payload.get("name") or "").strip()
    if not name:
        raise HTTPException(400, "Playlist name cannot be empty")
    with _db_lock:
        try:
            _conn.execute("UPDATE playlists SET name = ? WHERE id = ?", (name, playlist_id))
        except Exception as e:
            if "UNIQUE" in str(e).upper():
                raise HTTPException(400, f"A playlist named '{name}' already exists")
            raise HTTPException(500, f"Could not rename playlist: {e}")
    return {"id": playlist_id, "name": name}


@app.delete("/api/playlists/{playlist_id}")
def delete_playlist(playlist_id: int):
    with _db_lock:
        _conn.execute("DELETE FROM playlist_songs WHERE playlist_id = ?", (playlist_id,))
        _conn.execute("DELETE FROM playlists WHERE id = ?", (playlist_id,))
    return {"ok": True, "id": playlist_id}


# ----------------------------- Live boards --------------------------

@app.get("/api/live_boards")
def live_boards(q: str | None = None):
    boards = _read_live_board_index()
    query = (q or "").strip().lower()
    items = []
    for board in boards:
        if query and query not in board["title"].lower():
            continue
        song = _find_live_board_song(
            board,
            "id, title, artist, account, genre, bpm, duration, jpg_path",
        )
        item = dict(board)
        item["song"] = dict(song) if song else None
        item["image_count"] = 0
        item["video_count"] = 0
        item["latest_image_gen_id"] = None
        item["latest_video_gen_id"] = None
        if song:
            counts = _conn.execute(
                """SELECT kind, COUNT(*) AS n, MAX(id) AS latest
                   FROM gens
                   WHERE song_id=? AND status='completed' AND file_path IS NOT NULL
                   GROUP BY kind""",
                (song["id"],),
            ).fetchall()
            for r in counts:
                if r["kind"] == "image":
                    item["image_count"] = r["n"]
                    item["latest_image_gen_id"] = r["latest"]
                elif r["kind"] == "video":
                    item["video_count"] = r["n"]
                    item["latest_video_gen_id"] = r["latest"]
        items.append(item)
    return {"items": items, "total": len(items), "root": _safe_path(str(_LIVE_BOARDS_DIR))}


@app.get("/api/live_boards/{board_id:path}")
def live_board_detail(board_id: str):
    board_dir = _live_board_dir(board_id)
    shotlist = board_dir / "shotlist.md"
    if not shotlist.exists():
        raise HTTPException(404, "shotlist not found")

    board = next((b for b in _read_live_board_index() if b["id"] == board_id), None)
    if board is None:
        raise HTTPException(404, "board not found")

    detail = _parse_live_board_markdown(shotlist)
    song = _find_live_board_song(
        board,
        """id, title, artist, account, genre, bpm, duration, jpg_path,
           suno_style, suno_model""",
    )

    gens = []
    if song:
        gens = _rows(
            _conn.execute(
                """SELECT id, kind, tool, prompt, file_path, status, error, parent_gen_id, created_at
                   FROM gens WHERE song_id=? ORDER BY id DESC LIMIT 80""",
                (song["id"],),
            ).fetchall()
        )

    return {
        **board,
        **detail,
        "song": dict(song) if song else None,
        "gens": gens,
    }


def _fts_query(q: str) -> str:
    """Sanitize a user query for sqlite FTS5: tokenize on whitespace, quote each
    term, OR them together, allow prefix on the last term. Avoids syntax errors
    on user input like 'don't' or 'a-b'."""
    terms = [t for t in q.replace('"', " ").split() if t.strip()]
    if not terms:
        return ""
    quoted = [f'"{t}"' for t in terms]
    quoted[-1] = quoted[-1] + "*"
    return " OR ".join(quoted)


@app.get("/api/songs/{song_id}")
def get_song(song_id: int):
    song = _conn.execute(
        """SELECT s.id, s.suno_id, s.title, s.base_title, s.version, s.artist, s.account,
                  s.genre, s.bpm, s.prompt, s.duration, s.mp3_path, s.video_path,
                  s.mp3_path IS NULL AND s.video_path IS NOT NULL AS video_only,
                  s.jpg_path, s.txt_path,
                  s.wav_path, s.mid_path, s.suno_date, s.indexed_at, s.liked,
                  s.suno_play_count, s.suno_upvote_count, s.suno_is_liked,
                  s.suno_model, s.suno_style, s.suno_video_url,
                  s.youtube_url, s.youtube_id,
                  (SELECT COUNT(*) FROM play_history ph WHERE ph.song_id = s.id) AS play_count,
                  (SELECT MAX(played_at) FROM play_history ph WHERE ph.song_id = s.id) AS last_played_at
           FROM songs s WHERE s.id = ?""",
        (song_id,),
    ).fetchone()
    if song is None:
        raise HTTPException(404, "song not found")
    s = dict(song)

    s["lyrics"] = _rows(
        _conn.execute(
            "SELECT idx, text, section FROM lyric_lines WHERE song_id=? ORDER BY idx",
            (song_id,),
        ).fetchall()
    )

    s["derivatives"] = _rows(
        _conn.execute(
            """SELECT s2.id, s2.title, s2.version, r.kind, s2.jpg_path
               FROM relationships r JOIN songs s2 ON s2.id = r.child_id
               WHERE r.parent_id = ? ORDER BY s2.version""",
            (song_id,),
        ).fetchall()
    )
    s["sources"] = _rows(
        _conn.execute(
            """SELECT s2.id, s2.title, s2.version, r.kind, s2.jpg_path
               FROM relationships r JOIN songs s2 ON s2.id = r.parent_id
               WHERE r.child_id = ? ORDER BY s2.version""",
            (song_id,),
        ).fetchall()
    )

    s["gens"] = _rows(
        _conn.execute(
            """SELECT id, kind, tool, prompt, file_path, status, created_at
               FROM gens WHERE song_id=? ORDER BY id DESC""",
            (song_id,),
        ).fetchall()
    )

    note = _conn.execute(
        "SELECT body FROM notes WHERE song_id=?", (song_id,)
    ).fetchone()
    s["note"] = note["body"] if note else ""

    return s


@app.post("/api/songs/{song_id}/reveal")
def reveal_song_file(song_id: int, path: str | None = Query(None)):
    song = _conn.execute(
        "SELECT mp3_path, video_path, jpg_path, txt_path, wav_path, mid_path FROM songs WHERE id = ?",
        (song_id,),
    ).fetchone()
    if not song:
        raise HTTPException(404, "Song not found")
    target_str = path or song["mp3_path"] or song["video_path"] or song["jpg_path"] or song["txt_path"] or song["wav_path"] or song["mid_path"]
    if not target_str:
        raise HTTPException(404, "No local file path for this song")

    target = os.path.normpath(target_str)
    target_path = Path(target)
    if not target_path.exists():
        if target_path.parent.exists():
            target = str(target_path.parent)
        else:
            raise HTTPException(404, f"File not found on disk: {target}")

    import platform
    import subprocess
    try:
        if platform.system() == "Windows":
            if os.path.isfile(target):
                # Using a single string with quotes around path avoids Python list2cmdline quoting the /select switch
                subprocess.Popen(f'explorer /select,"{os.path.normpath(target)}"')
            else:
                subprocess.Popen(f'explorer "{os.path.normpath(target)}"')
        elif platform.system() == "Darwin":
            if os.path.isfile(target):
                subprocess.Popen(["open", "-R", target])
            else:
                subprocess.Popen(["open", target])
        else:
            if os.path.isfile(target):
                subprocess.Popen(["xdg-open", os.path.dirname(target)])
            else:
                subprocess.Popen(["xdg-open", target])
    except Exception as e:
        raise HTTPException(500, f"Could not reveal file: {e}")
    return {"ok": True, "path": target}


@app.get("/api/songs/{song_id}/related")
def related_songs(song_id: int, limit: int = Query(20, ge=1, le=100)):
    s = _conn.execute(
        "SELECT id, account, title, base_title, version, genre, mfcc FROM songs WHERE id=?", (song_id,)
    ).fetchone()
    if s is None:
        raise HTTPException(404, "song not found")

    song_fields = (
        "id, title, base_title, version, account, genre, bpm, duration, "
        "mp3_path, video_path, jpg_path, liked, suno_id, suno_play_count, suno_upvote_count, "
        "(SELECT COUNT(*) FROM gens g WHERE g.song_id = songs.id) AS gens_count, "
        "(video_path IS NOT NULL AND mp3_path IS NULL) AS video_only"
    )

    seen = {song_id}
    results = []

    def add_rows(rows, reason):
        for r in rows:
            if r["id"] not in seen and len(results) < limit:
                seen.add(r["id"])
                d = dict(r)
                if "reason" not in d or not d["reason"]:
                    d["reason"] = reason
                results.append(d)

    # 1. Direct Parent / Child derivatives from relationships table (remixes, covers, versions)
    rel_rows = _conn.execute(f"""
        SELECT {song_fields}, r.kind AS reason
        FROM relationships r
        JOIN songs ON (songs.id = r.child_id AND r.parent_id = ?) OR (songs.id = r.parent_id AND r.child_id = ?)
    """, (song_id, song_id)).fetchall()
    add_rows(rel_rows, "relationship")

    # 2. Exact same base_title (siblings/versions across same account and all accounts)
    base_title = s["base_title"]
    if base_title:
        siblings = _conn.execute(f"""
            SELECT {song_fields}, 'same_name' AS reason
            FROM songs
            WHERE LOWER(base_title) = LOWER(?) AND id != ?
            ORDER BY (account = ?) DESC, version ASC, id ASC
        """, (base_title, song_id, s["account"])).fetchall()
        add_rows(siblings, "same_name")

    # 3. Substring / Remix / Cover Title Matches
    if base_title and len(base_title) >= 3:
        title_matches = _conn.execute(f"""
            SELECT {song_fields}, 'title_match' AS reason
            FROM songs
            WHERE (title LIKE ? OR base_title LIKE ?) AND id != ?
            ORDER BY suno_play_count DESC, id DESC
            LIMIT ?
        """, (f"%{base_title}%", f"%{base_title}%", song_id, limit)).fetchall()
        add_rows(title_matches, "title_match")

    # 4. Audio Fingerprint (MFCC) Cosine Similarity
    if s["mfcc"] and len(results) < limit:
        try:
            from .fingerprint import cosine_sim
            src_vec = json.loads(s["mfcc"])
            mfcc_rows = _conn.execute(
                f"SELECT {song_fields}, mfcc FROM songs WHERE id != ? AND mfcc IS NOT NULL"
            ).fetchall()
            scored = []
            for row in mfcc_rows:
                if row["id"] in seen:
                    continue
                try:
                    vec = json.loads(row["mfcc"])
                    sim = cosine_sim(src_vec, vec)
                    if sim >= 0.70:
                        d = dict(row)
                        d.pop("mfcc", None)
                        d["reason"] = "audio_fingerprint"
                        d["similarity"] = round(sim, 3)
                        scored.append(d)
                except Exception:
                    continue
            scored.sort(key=lambda x: -x["similarity"])
            for item in scored:
                if item["id"] not in seen and len(results) < limit:
                    seen.add(item["id"])
                    results.append(item)
        except Exception:
            pass

    # 5. Genre / Style matching (fills remainder with matching musical genres instead of random songs)
    if len(results) < limit and s["genre"]:
        first_genre = s["genre"].split(",")[0].strip()
        if first_genre and len(first_genre) >= 3:
            genre_rows = _conn.execute(f"""
                SELECT {song_fields}, 'genre' AS reason
                FROM songs
                WHERE genre LIKE ? AND id != ?
                ORDER BY suno_play_count DESC, id DESC
                LIMIT ?
            """, (f"%{first_genre}%", song_id, limit - len(results))).fetchall()
            add_rows(genre_rows, "genre")

    return results


@app.post("/api/fingerprint-all")
def fingerprint_all_songs():
    from .fingerprint import extract_mfcc
    from .db import connect as _connect
    def _run():
        conn2 = _connect()
        try:
            rows = conn2.execute(
                "SELECT id, mp3_path FROM songs WHERE mfcc IS NULL AND mp3_path IS NOT NULL"
            ).fetchall()
            for row in rows:
                vec = extract_mfcc(row["mp3_path"])
                if vec:
                    conn2.execute(
                        "UPDATE songs SET mfcc=? WHERE id=?",
                        (json.dumps(vec), row["id"])
                    )
        finally:
            conn2.close()
    threading.Thread(target=_run, daemon=True).start()
    count = _conn.execute("SELECT COUNT(*) as n FROM songs WHERE mfcc IS NULL").fetchone()
    return {"status": "started", "pending": count["n"] if count else 0}


# ----------------------------- Sortability + plays + likes ----------

@app.post("/api/songs/{song_id}/like")
def toggle_like(song_id: int):
    row = _conn.execute("SELECT liked FROM songs WHERE id=?", (song_id,)).fetchone()
    if row is None:
        raise HTTPException(404, "song not found")
    new_val = 0 if row["liked"] else 1
    with _db_lock:
        _conn.execute("UPDATE songs SET liked=? WHERE id=?", (new_val, song_id))
    return {"id": song_id, "liked": bool(new_val)}


@app.post("/api/songs/{song_id}/play")
def record_play(song_id: int, payload: dict = Body({})):
    """Frontend should call this when audio actually plays.

    Body: {ms_played?: int}. ms_played is total milliseconds the user listened
    to before navigating away or pausing — frontend should send the final value.
    Each call inserts one row in play_history.
    """
    row = _conn.execute("SELECT id FROM songs WHERE id=?", (song_id,)).fetchone()
    if row is None:
        raise HTTPException(404, "song not found")
    ms_played = (payload or {}).get("ms_played")
    if ms_played is not None:
        try: ms_played = int(ms_played)
        except (TypeError, ValueError): ms_played = None
    with _db_lock:
        _conn.execute(
            "INSERT INTO play_history(song_id, ms_played) VALUES(?,?)",
            (song_id, ms_played),
        )
        ym_str = datetime.now().strftime("%Y_%m")
        p_row = _conn.execute("SELECT id FROM playlists WHERE name = ?", (ym_str,)).fetchone()
        if not p_row:
            cur = _conn.execute("INSERT INTO playlists (name) VALUES (?)", (ym_str,))
            playlist_id = cur.lastrowid
        else:
            playlist_id = p_row["id"]

        exists = _conn.execute(
            "SELECT 1 FROM playlist_songs WHERE playlist_id = ? AND song_id = ?",
            (playlist_id, song_id)
        ).fetchone()
        if not exists:
            max_idx_row = _conn.execute(
                "SELECT MAX(idx) FROM playlist_songs WHERE playlist_id = ?", (playlist_id,)
            ).fetchone()
            next_idx = (max_idx_row[0] + 1) if (max_idx_row and max_idx_row[0] is not None) else 0
            _conn.execute(
                "INSERT INTO playlist_songs (playlist_id, song_id, idx) VALUES (?, ?, ?)",
                (playlist_id, song_id, next_idx)
            )
    return {"ok": True}


@app.get("/api/songs/{song_id}/plays")
def song_plays(song_id: int):
    row = _conn.execute(
        """SELECT COUNT(*) AS plays, MAX(played_at) AS last,
                  COALESCE(SUM(ms_played), 0) AS total_ms
           FROM play_history WHERE song_id = ?""",
        (song_id,),
    ).fetchone()
    return dict(row) if row else {"plays": 0, "last": None, "total_ms": 0}


@app.get("/api/top-songs")
def top_songs(
    by: str = Query("popular", regex="^(popular|liked|gens|recent_played)$"),
    limit: int = Query(20, ge=1, le=200),
    account: str | None = None,
):
    """Curated top lists. Equivalent to /api/songs?sort=... but defaults to
    sensible paged result and excludes never-played items for popular/recent_played."""
    where = []
    args: list = []
    if account:
        raw_accounts = _expand_account(account)
        placeholders = ",".join("?" * len(raw_accounts))
        where.append(f"s.account IN ({placeholders})")
        args.extend(raw_accounts)

    base = """
        SELECT s.id, s.title, s.base_title, s.version, s.account, s.genre, s.bpm,
               s.duration, s.jpg_path, s.liked,
               (SELECT COUNT(*) FROM play_history ph WHERE ph.song_id = s.id) AS play_count,
               (SELECT MAX(played_at) FROM play_history ph WHERE ph.song_id = s.id) AS last_played_at,
               (SELECT COUNT(*) FROM gens g WHERE g.song_id = s.id AND g.status='completed') AS gens_count
        FROM songs s
    """
    if by == "popular":
        where.append("(SELECT COUNT(*) FROM play_history ph WHERE ph.song_id = s.id) > 0")
        order = "play_count DESC, s.id DESC"
    elif by == "liked":
        where.append("s.liked = 1")
        order = "s.id DESC"
    elif by == "gens":
        where.append("(SELECT COUNT(*) FROM gens g WHERE g.song_id = s.id AND g.status='completed') > 0")
        order = "gens_count DESC, s.id DESC"
    else:  # recent_played
        where.append("(SELECT MAX(played_at) FROM play_history ph WHERE ph.song_id = s.id) IS NOT NULL")
        order = "last_played_at DESC, s.id DESC"

    sql = base + (" WHERE " + " AND ".join(where) if where else "") + f" ORDER BY {order} LIMIT ?"
    args.append(limit)
    rows = _conn.execute(sql, args).fetchall()
    return _rows(rows)


# ----------------------------- Notes --------------------------------

@app.put("/api/songs/{song_id}/notes")
def put_note(song_id: int, payload: dict = Body(...)):
    body = (payload or {}).get("body", "")
    with _db_lock:
        _conn.execute(
            """INSERT INTO notes(song_id, body, updated_at)
               VALUES(?, ?, datetime('now'))
               ON CONFLICT(song_id) DO UPDATE SET
                 body=excluded.body, updated_at=excluded.updated_at""",
            (song_id, body),
        )
    return {"ok": True}


# ----------------------------- Prompts ------------------------------

@app.get("/api/prompts")
def list_prompts(q: str | None = None, category: str | None = None, tag: str | None = None):
    where = []
    args: list = []
    if q:
        where.append("(name LIKE ? OR template LIKE ? OR category LIKE ? OR tags LIKE ?)")
        like = f"%{q}%"
        args.extend([like, like, like, like])
    if category:
        where.append("category = ?")
        args.append(category)
    if tag:
        where.append("tags LIKE ?")
        args.append(f"%{tag.lower()}%")
    sql = f"""SELECT id, name, category, tags, template, default_vars_json,
                     use_count, last_used_at, created_at
              FROM prompts
              {'WHERE ' + ' AND '.join(where) if where else ''}
              ORDER BY use_count DESC, name"""
    rows = _conn.execute(sql, args).fetchall()
    return _rows(rows)


@app.get("/api/prompts/categories")
def prompt_categories():
    rows = _conn.execute(
        "SELECT category, COUNT(*) AS n FROM prompts WHERE category IS NOT NULL GROUP BY category ORDER BY n DESC"
    ).fetchall()
    return _rows(rows)


_PROMPT_TAG_KEYWORDS = [
    # Cinematographers / directors
    "wes anderson", "stanley kubrick", "wong kar-wai", "denis villeneuve",
    "roger deakins", "emmanuel lubezki", "christopher doyle", "darren aronofsky",
    "spike jonze", "michel gondry", "david fincher", "lana wachowski",
    "hayao miyazaki", "satoshi kon", "akira kurosawa",
    # Music video / film aesthetics
    "mtv early 90s", "y2k aesthetic", "vaporwave", "synthwave", "lofi",
    "a24 indie", "hyperpop", "bladerunner", "matrix",
    # Film stocks / cameras
    "polaroid", "super 8mm", "16mm film", "35mm film", "vhs", "iphone vertical",
    "dslr", "drone overhead", "go pro",
    # Concert / live moods
    "outdoor concert", "stadium lights", "underground rave", "festival rave",
    "live performance", "casual photo", "professional party photographer",
    # Lighting / palette
    "neon noir", "golden hour", "dawn light", "dusk", "rain-slicked",
    "moody", "ethereal", "cinematic", "dreamy", "atmospheric",
]


def _auto_extract_tags(template: str) -> list[str]:
    """Find any of the curated keywords inside the template (case-insensitive)."""
    tl = (template or "").lower()
    found = []
    for kw in _PROMPT_TAG_KEYWORDS:
        if kw in tl:
            found.append(kw)
    return found


def _auto_name_from_template(template: str) -> str:
    """If user didn't give a name, use the first ~40 chars of template stripped clean."""
    t = (template or "").strip()
    # Pull first sentence-ish, strip newlines
    head = t.split("\n", 1)[0].split(".", 1)[0]
    head = " ".join(head.split())[:48]
    if not head:
        head = "Untitled prompt"
    # Make unique-ish by appending a short random suffix
    import secrets
    return f"{head} ({secrets.token_hex(2)})"


@app.post("/api/prompts")
def create_prompt(payload: dict = Body(...)):
    template = (payload.get("template") or "").strip()
    if not template:
        raise HTTPException(400, "template required")
    name = (payload.get("name") or "").strip()
    if not name:
        name = _auto_name_from_template(template)
    category = (payload.get("category") or "").strip() or None
    # Tags: prefer user-provided, else auto-extract
    raw_tags = payload.get("tags")
    if isinstance(raw_tags, list):
        tags = ",".join(t.strip().lower() for t in raw_tags if t and t.strip())
    elif isinstance(raw_tags, str) and raw_tags.strip():
        tags = ",".join(t.strip().lower() for t in raw_tags.split(",") if t.strip())
    else:
        tags = ",".join(_auto_extract_tags(template))
    tags = tags or None
    default_vars = json.dumps(payload.get("default_vars") or {})

    with _db_lock:
        _conn.execute(
            """INSERT INTO prompts(name, category, tags, template, default_vars_json) VALUES(?,?,?,?,?)
               ON CONFLICT(name) DO UPDATE SET
                 category=excluded.category,
                 tags=excluded.tags,
                 template=excluded.template,
                 default_vars_json=excluded.default_vars_json""",
            (name, category, tags, template, default_vars),
        )
    return {"ok": True, "name": name, "tags": tags.split(",") if tags else []}


@app.get("/api/prompt-tags")
def list_prompt_tags():
    """Curated tag chips for the Generate tab — cinematographers, aesthetics,
    cameras, concert moods. Click a chip to append it to the prompt."""
    return {
        "Cinematographers / directors": [
            "Wes Anderson", "Stanley Kubrick", "Wong Kar-wai",
            "Denis Villeneuve", "Roger Deakins", "Emmanuel Lubezki",
            "Christopher Doyle", "David Fincher", "Spike Jonze",
            "Michel Gondry", "Hayao Miyazaki", "Satoshi Kon",
        ],
        "Music video / film aesthetics": [
            "MTV early 90s", "y2k aesthetic", "vaporwave", "synthwave",
            "A24 indie film", "lofi", "hyperpop visual", "bladerunner neon",
            "dreamcore", "weirdcore", "anime opening sequence",
        ],
        "Camera / film stock": [
            "polaroid", "super 8mm", "16mm film", "35mm film",
            "VHS tape", "iphone vertical", "DSLR shallow DOF",
            "drone overhead", "GoPro POV", "disposable camera flash",
        ],
        "Concert / live": [
            "outdoor concert", "festival rave", "underground rave",
            "stadium lights", "casual phone footage", "professional party photographer",
            "live performance from stage", "crowd surfing POV",
        ],
        "Lighting / mood": [
            "neon noir", "golden hour", "dawn light", "dusk",
            "rain-slicked streets", "moody", "ethereal", "cinematic",
            "dreamy soft focus", "atmospheric haze",
        ],
    }


@app.post("/api/prompts/{prompt_id}/used")
def mark_prompt_used(prompt_id: int):
    with _db_lock:
        _conn.execute(
            """UPDATE prompts SET use_count=use_count+1, last_used_at=datetime('now')
               WHERE id=?""",
            (prompt_id,),
        )
    return {"ok": True}


@app.delete("/api/prompts/{prompt_id}")
def delete_prompt(prompt_id: int):
    with _db_lock:
        _conn.execute("DELETE FROM prompts WHERE id=?", (prompt_id,))
    return {"ok": True}


# ----------------------------- Gens (manual upload) -----------------

@app.get("/api/songs/{song_id}/gens")
def list_gens(song_id: int):
    rows = _conn.execute(
        """SELECT id, kind, tool, prompt, file_path, status, created_at
           FROM gens WHERE song_id=? ORDER BY id DESC""",
        (song_id,),
    ).fetchall()
    return _rows(rows)


@app.post("/api/songs/{song_id}/gens/upload")
async def create_gen_upload(
    song_id: int,
    tool: str = Query("manual"),
    kind: str = Query("image"),
    prompt: str = Query(""),
    file: UploadFile = File(...),
):
    s = _conn.execute("SELECT id FROM songs WHERE id=?", (song_id,)).fetchone()
    if s is None:
        raise HTTPException(404, "song not found")

    GENS_DIR.mkdir(parents=True, exist_ok=True)
    suffix = Path(file.filename or "blob").suffix.lower() or ".bin"
    safe = "".join(c for c in (file.filename or "") if c.isalnum() or c in "._-")[:60] or "gen"
    out = GENS_DIR / f"song{song_id}_{int(asyncio.get_event_loop().time()*1000)}_{safe}"
    if not out.suffix:
        out = out.with_suffix(suffix)
    contents = await file.read()
    out.write_bytes(contents)

    with _db_lock:
        cur = _conn.execute(
            """INSERT INTO gens(song_id, kind, tool, prompt, file_path, status)
               VALUES(?,?,?,?,?,?)""",
            (song_id, kind, tool, prompt, str(out).replace("\\", "/"), "completed"),
        )
        gen_id = cur.lastrowid

    return {"id": gen_id, "file_path": str(out)}


# ----------------------------- AI tooling ---------------------------

def _song_for_ai(song_id: int) -> dict:
    s = _conn.execute(
        """SELECT id, title, genre, bpm, prompt FROM songs WHERE id=?""",
        (song_id,),
    ).fetchone()
    if not s:
        raise HTTPException(404, "song not found")
    out = dict(s)
    out["lyrics"] = _rows(
        _conn.execute(
            "SELECT idx, text, section FROM lyric_lines WHERE song_id=? ORDER BY idx LIMIT 16",
            (song_id,),
        ).fetchall()
    )
    return out


_WMO_WEATHER = {
    0: "clear sky",
    1: "mainly clear",
    2: "partly cloudy",
    3: "overcast",
    45: "fog",
    48: "rime fog",
    51: "light drizzle",
    53: "drizzle",
    55: "heavy drizzle",
    61: "light rain",
    63: "rain",
    65: "heavy rain",
    71: "light snow",
    73: "snow",
    75: "heavy snow",
    80: "light rain showers",
    81: "rain showers",
    82: "violent rain showers",
    95: "thunderstorm",
}


def _daypart(hour: int) -> str:
    if 5 <= hour < 11:
        return "morning"
    if 11 <= hour < 17:
        return "afternoon"
    if 17 <= hour < 22:
        return "evening"
    return "late night"


@app.get("/api/dj/context")
def dj_context(
    place: str = Query("Vancouver"),
    latitude: float | None = None,
    longitude: float | None = None,
):
    """Lightweight topical context for the DJ host. Uses Open-Meteo's no-key
    public APIs for weather; if weather lookup fails, the rest still works."""
    now = datetime.now().astimezone()
    date_fmt = "%A, %B %#d, %Y" if os.name == "nt" else "%A, %B %-d, %Y"
    time_fmt = "%#I:%M %p" if os.name == "nt" else "%-I:%M %p"
    out = {
        "now": now.isoformat(),
        "date": now.strftime(date_fmt),
        "time": now.strftime(time_fmt),
        "daypart": _daypart(now.hour),
        "place": place,
        "weather": None,
        "source": "Open-Meteo",
    }
    try:
        lat, lon, resolved = latitude, longitude, place
        with httpx.Client(timeout=6.0, follow_redirects=True) as client:
            if lat is None or lon is None:
                geo = client.get(
                    "https://geocoding-api.open-meteo.com/v1/search",
                    params={"name": place, "count": 1, "language": "en", "format": "json"},
                )
                geo.raise_for_status()
                results = geo.json().get("results") or []
                if not results:
                    raise ValueError("place not found")
                g = results[0]
                lat, lon = float(g["latitude"]), float(g["longitude"])
                bits = [g.get("name"), g.get("admin1"), g.get("country")]
                resolved = ", ".join([b for b in bits if b])
            wx = client.get(
                "https://api.open-meteo.com/v1/forecast",
                params={
                    "latitude": lat,
                    "longitude": lon,
                    "current": "temperature_2m,precipitation,weather_code,wind_speed_10m",
                    "temperature_unit": "celsius",
                    "wind_speed_unit": "kmh",
                    "timezone": "auto",
                },
            )
            wx.raise_for_status()
            cur = (wx.json() or {}).get("current") or {}
            code = int(cur.get("weather_code") or 0)
            out["place"] = resolved
            out["weather"] = {
                "summary": _WMO_WEATHER.get(code, "interesting weather"),
                "temperature_c": cur.get("temperature_2m"),
                "precipitation": cur.get("precipitation"),
                "wind_kph": cur.get("wind_speed_10m"),
                "unit": "celsius",
                "code": code,
            }
    except Exception as e:
        out["weather_error"] = str(e)[:160]
    return out


@app.get("/api/radio/shows")
def radio_shows(limit: int = Query(30, ge=1, le=100)):
    return {"items": list_radio_shows(limit)}


@app.get("/api/radio/live")
def radio_live(place: str = Query("Vancouver")):
    with _db_lock:
        return get_live_station_state(_conn, place=place)


@app.get("/api/radio/dayparts")
def radio_dayparts():
    return {"dayparts": DAYPARTS}


@app.api_route("/api/radio/stream.mp3", methods=["GET", "HEAD"])
async def radio_stream_mp3(request: Request):
    headers = {
        "Cache-Control": "no-cache, no-store, must-revalidate",
        "Pragma": "no-cache",
        "Expires": "0",
        "Connection": "keep-alive",
        "Icy-Name": "myspot 24/7 AI Radio",
        "Icy-Genre": "AI / Indie / Lo-Fi",
    }
    if request.method == "HEAD":
        return Response(media_type="audio/mpeg", headers=headers)
    return StreamingResponse(
        live_mp3_stream_generator(),
        media_type="audio/mpeg",
        headers=headers,
    )



@app.get("/api/radio/stream/meta")
def radio_stream_meta():
    return get_stream_metadata()


@app.get("/api/radio/shows/today")
def radio_today(show_date: str | None = None):
    show = load_weekday_morning_show(show_date)
    if show is None:
        raise HTTPException(404, "weekday morning show not built yet")
    return show


@app.get("/api/radio/shows/{show_id}")
def radio_show(show_id: str):
    show = load_radio_show(show_id)
    if show is None:
        raise HTTPException(404, "radio show not found")
    return show


@app.post("/api/radio/shows/weekday-morning")
def radio_build_weekday_morning(payload: dict = Body(default_factory=dict)):
    with _db_lock:
        return build_weekday_morning_show(
            _conn,
            show_date=(payload or {}).get("date"),
            place=(payload or {}).get("place") or "Vancouver",
            target_hours=float((payload or {}).get("targetHours") or 1),
            air_time=(payload or {}).get("airTime") or "06:00",
            force=bool((payload or {}).get("force")),
        )


@app.post("/api/radio/shows/daypart")
def radio_build_daypart(payload: dict = Body(default_factory=dict)):
    with _db_lock:
        target_h = (payload or {}).get("targetHours")
        return build_daypart_show(
            _conn,
            show_date=(payload or {}).get("date"),
            daypart=(payload or {}).get("daypart") or "morning",
            place=(payload or {}).get("place") or "Vancouver",
            target_hours=float(target_h) if target_h is not None else None,
            air_time=(payload or {}).get("airTime"),
            force=bool((payload or {}).get("force")),
            render_voice=bool((payload or {}).get("renderVoice", True)),
        )


@app.get("/api/health")
def health():
    tools = tool_status()
    # Annotate where each key came from (or None if unconfigured)
    key_map = {
        "claude": "ANTHROPIC_API_KEY",
        "deepseek": "DEEPSEEK_API_KEY",
        "groq": "GROQ_API_KEY",
        "cerebras": "CEREBRAS_API_KEY",
        "gemini-text": "GEMINI_API_KEY",
        "nano-banana": "GEMINI_API_KEY",
        "grok": "XAI_API_KEY",
        "inspire": "GEMINI_API_KEY",
        "hf-flux": "HF_TOKEN",
        "hf-ltx-video": "HF_TOKEN",
        "openai-gpt-image-2": "OPENAI_API_KEY",
        "openai-gpt-image-1.5": "OPENAI_API_KEY",
        "openai-gpt-image-mini": "OPENAI_API_KEY",
    }
    for tool, info in tools.items():
        info["source"] = secret_source(key_map.get(tool, ""))
    return {
        "tools": tools,
        "ffmpeg": have_ffmpeg(),
        "queue_running": job_queue.is_running(),
    }


@app.post("/api/reload-env")
def reload_env_endpoint():
    """Re-read .env from disk so newly-pasted keys take effect without
    restarting the server. The AI tool modules also read on each call,
    so a fresh value will be picked up immediately after this returns."""
    cache = reload_env()
    return {"ok": True, "loaded_keys": sorted(cache.keys())}


_SETTINGS_KEYS = {
    "sunolibrary": "SUNO_LIBRARY",
    "sunometadb": "SUNO_META_DB",
    "assetsdir": "ASSETS_DIR",
}

_IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".gif"}
_VIDEO_EXTS = {".mp4", ".mkv", ".webm", ".mov", ".avi"}


def _path_status(raw: str, *, want_dir: bool = True) -> dict:
    """Describe a configured path so the UI can show whether it is usable
    before the user commits to saving it."""
    p = Path(raw)
    # Report forward slashes everywhere so the panel doesn't mix separator
    # styles between typed, server-loaded, and picker-chosen paths.
    out = {"path": str(p).replace("\\", "/"), "exists": False, "is_dir": False,
           "media_files": None, "media_files_capped": False, "subdirs": None}
    try:
        out["exists"] = p.exists()
        out["is_dir"] = p.is_dir()
    except OSError:
        return out
    if not out["exists"]:
        return out
    if want_dir and out["is_dir"]:
        # Shallow count only — a deep rglob over a big library would make the
        # settings panel hang every time it opens.
        # One pass, two counts: images/video for the media library, and
        # subfolders for the music library (whose MP3s sit one level down, in
        # per-account folders — so a media count there would read as a bogus 0).
        n = 0
        subdirs = 0
        capped = False
        try:
            for child in p.iterdir():
                try:
                    if child.is_dir():
                        subdirs += 1
                        continue
                except OSError:
                    continue
                if child.suffix.lower() in (_IMAGE_EXTS | _VIDEO_EXTS):
                    n += 1
                if n >= 5000:
                    capped = True
                    break
        except OSError:
            n = 0
        out["media_files"] = n
        out["media_files_capped"] = capped
        out["subdirs"] = subdirs
    return out


@app.get("/api/settings")
def get_settings():
    """Return current directory configuration, plus per-path health so the UI
    can flag a typo'd or missing folder instead of silently doing nothing."""
    indexed = _conn.execute("SELECT COUNT(*) FROM assets").fetchone()[0]
    _fs = lambda p: str(p).replace("\\", "/")
    return {
        "sunolibrary": _fs(config.SUNO_LIBRARY),
        "sunometadb": _fs(config.SUNO_META_DB),
        "assetsdir": _fs(config.ASSETS_DIR),
        "envfile": _fs(config.ENV_FILE),
        "status": {
            "sunolibrary": _path_status(str(config.SUNO_LIBRARY)),
            "sunometadb": _path_status(str(config.SUNO_META_DB), want_dir=False),
            "assetsdir": _path_status(str(config.ASSETS_DIR)),
        },
        "assets_indexed": indexed,
        "reindexing": _reindex_state["running"],
    }


@app.get("/api/settings/check")
def check_settings_path(path: str = Query(...), dir: bool = Query(True)):
    """Validate a path the user has typed but not saved yet."""
    return _path_status(path.strip(), want_dir=dir)


# --------------------------- Folder picker --------------------------
#
# Browsing the filesystem is loopback-only. myspot can be published through a
# Cloudflare tunnel (start_public.bat) with no authentication in front of it,
# and a directory listing would hand anyone with that URL a map of the whole
# disk. Remote clients can still type a path into Settings by hand.
# Set MYSPOT_ALLOW_REMOTE_BROWSE=1 in .env to lift this.

_DB_EXTS = {".db", ".sqlite", ".sqlite3"}
_FS_ENTRY_LIMIT = 2000


def _is_local_request(request: Request) -> bool:
    host = (request.client.host if request.client else "") or ""
    return host in ("127.0.0.1", "::1", "localhost", "::ffff:127.0.0.1")


def _require_local_browse(request: Request):
    if _is_local_request(request):
        return
    if (os.environ.get("MYSPOT_ALLOW_REMOTE_BROWSE")
            or config._ENV_CACHE.get("MYSPOT_ALLOW_REMOTE_BROWSE")):
        return
    raise HTTPException(
        403,
        "Folder browsing is available only on the machine running myspot. "
        "Type the path instead, or set MYSPOT_ALLOW_REMOTE_BROWSE=1.",
    )


def _drive_roots() -> list[str]:
    """Windows drive letters that are actually present; '/' elsewhere."""
    if os.name != "nt":
        return ["/"]
    out = []
    for letter in "ABCDEFGHIJKLMNOPQRSTUVWXYZ":
        root = f"{letter}:/"
        try:
            if os.path.exists(root):
                out.append(root)
        except OSError:
            continue
    return out


@app.get("/api/fs/list")
def fs_list(
    request: Request,
    path: str = Query("", description="Directory to list; empty = drive roots"),
    mode: str = Query("dir", pattern="^(dir|file)$"),
):
    """List subfolders of `path` so the UI can offer a folder picker.

    mode="file" additionally lists SQLite files (for the Suno metadata DB).
    """
    _require_local_browse(request)

    drives = _drive_roots()
    raw = (path or "").strip()

    if not raw:
        # Landing view: drives plus the folders already in use, so the common
        # case is one click rather than a walk down from the drive root.
        shortcuts = []
        for label, p in (
            ("Media library", config.ASSETS_DIR),
            ("Music library", config.SUNO_LIBRARY),
            ("Home", Path.home()),
            ("Desktop", Path.home() / "Desktop"),
        ):
            try:
                if p.exists() and p.is_dir():
                    shortcuts.append({"name": label, "path": str(p).replace("\\", "/")})
            except OSError:
                continue
        return {
            "path": "", "parent": None, "drives": drives,
            "entries": [{"name": d, "path": d, "kind": "dir"} for d in drives],
            "shortcuts": shortcuts, "media_files": None, "truncated": False,
        }

    p = Path(raw)
    if not p.exists():
        raise HTTPException(404, f"not found: {raw}")
    if not p.is_dir():
        p = p.parent          # a file was passed — show its folder

    entries = []
    truncated = False
    media_files = 0
    try:
        for child in sorted(p.iterdir(), key=lambda c: c.name.lower()):
            try:
                is_dir = child.is_dir()
            except OSError:
                continue
            if is_dir:
                if child.name.startswith("$") or child.name.startswith("."):
                    continue          # recycle bin, system + dotfolders
                entries.append({
                    "name": child.name,
                    "path": str(child).replace("\\", "/"),
                    "kind": "dir",
                })
            else:
                ext = child.suffix.lower()
                if ext in (_IMAGE_EXTS | _VIDEO_EXTS):
                    media_files += 1
                if mode == "file" and ext in _DB_EXTS:
                    entries.append({
                        "name": child.name,
                        "path": str(child).replace("\\", "/"),
                        "kind": "file",
                    })
            if len(entries) >= _FS_ENTRY_LIMIT:
                truncated = True
                break
    except PermissionError:
        raise HTTPException(403, f"permission denied: {p}")
    except OSError as e:
        raise HTTPException(400, f"cannot read {p}: {e}")

    here = str(p).replace("\\", "/")
    parent = str(p.parent).replace("\\", "/")
    if parent == here:            # already at a drive root
        parent = ""

    return {
        "path": here,
        "parent": parent,
        "drives": drives,
        "entries": entries,
        "shortcuts": [],
        "media_files": media_files,
        "truncated": truncated,
    }


@app.post("/api/settings")
def update_settings(payload: dict = Body(...)):
    """Update directory paths in the .env file. Applies immediately (no restart)
    and reindexes when a library root changed."""
    ENV_FILE = config.ENV_FILE
    updates = {}
    for key in _SETTINGS_KEYS:
        if key in payload and payload[key]:
            updates[key] = str(payload[key]).strip().replace("\\", "/").rstrip("/")

    if not updates:
        return {"ok": False, "error": "no valid keys to update"}

    # Reject paths that don't exist — saving a typo used to look like success
    # and then quietly produce an empty library.
    if not payload.get("allow_missing"):
        missing = [
            k for k, v in updates.items()
            if not _path_status(v, want_dir=(k != "sunometadb"))["exists"]
        ]
        if missing:
            return {
                "ok": False,
                "error": "path not found: " + ", ".join(f"{k}={updates[k]}" for k in missing),
                "missing": missing,
            }

    # Read current .env
    lines = []
    if ENV_FILE.exists():
        lines = ENV_FILE.read_text(encoding="utf-8").splitlines()

    env_key_map = _SETTINGS_KEYS

    # Read the *live* values — a frozen import would go stale after the first
    # save in this process and suppress the reindex on the next one.
    old_paths = {
        "sunolibrary": str(config.SUNO_LIBRARY),
        "sunometadb": str(config.SUNO_META_DB),
        "assetsdir": str(config.ASSETS_DIR),
    }
    new_lines = []
    updated_keys = set()
    for line in lines:
        stripped = line.strip()
        replaced = False
        for json_key, env_key in env_key_map.items():
            if json_key in updates and (
                stripped.startswith(f"{env_key}=") or
                stripped.startswith(f"export {env_key}=")
            ):
                prefix = "export " if stripped.startswith("export ") else ""
                new_lines.append(f"{prefix}{env_key}={updates[json_key]}")
                updated_keys.add(json_key)
                replaced = True
                break
        if not replaced:
            new_lines.append(line)

    # Append any keys not found in existing file
    for json_key, env_key in env_key_map.items():
        if json_key in updates and json_key not in updated_keys:
            new_lines.append(f"{env_key}={updates[json_key]}")
            updated_keys.add(json_key)

    ENV_FILE.write_text("\n".join(new_lines) + "\n", encoding="utf-8")
    reload_env()

    # Reindex whenever a scanned root moved — the media library (assetsdir)
    # counts, not just the music library.
    def _moved(key: str) -> bool:
        new = updates.get(key)
        if not new:
            return False
        return new.replace("\\", "/").rstrip("/").lower() != \
            old_paths[key].replace("\\", "/").rstrip("/").lower()

    changed = [k for k in ("sunolibrary", "assetsdir", "sunometadb") if _moved(k)]
    # Only the media folder moved → rescan just the media folder, which takes
    # seconds instead of grinding through the whole music library.
    scope = "assets" if changed == ["assetsdir"] else "all"
    reindex_triggered = False
    if changed and not _reindex_state["running"]:
        threading.Thread(target=_reindex_runner, args=(scope,), daemon=True).start()
        reindex_triggered = True

    return {
        "ok": True,
        "updated": sorted(updated_keys),
        "changed": changed,
        "reindex_triggered": reindex_triggered,
        "reindex_scope": scope if reindex_triggered else None,
        "reindex_busy": bool(changed and not reindex_triggered),
        "settings": {k: str(getattr(config, v)) for k, v in _SETTINGS_KEYS.items()},
    }


@app.post("/api/upload-test-mp3")
async def upload_test_mp3(file: UploadFile = File(...)):
    """Upload a test MP3 to the SUNO_LIBRARY root for quick testing."""
    if not file.filename or not file.filename.lower().endswith(".mp3"):
        raise HTTPException(400, "Only .mp3 files are accepted")
    import shutil
    dest = config.SUNO_LIBRARY / "test" / file.filename
    dest.parent.mkdir(parents=True, exist_ok=True)
    with open(dest, "wb") as f:
        shutil.copyfileobj(file.file, f)
    # Trigger quick reindex to pick up the new file
    if not _reindex_state["running"]:
        threading.Thread(target=_reindex_runner, daemon=True).start()
    return {"ok": True, "path": str(dest), "filename": file.filename}



@app.post("/api/songs/{song_id}/enhance-prompt")
def api_enhance_prompt(song_id: int, payload: dict = Body({})):
    song = _song_for_ai(song_id)
    seed = (payload or {}).get("seed", "")
    model = (payload or {}).get("model", "deepseek")
    image_prompt = (payload or {}).get("image_prompt") or None
    return ai_enhance_prompt(model, song, user_seed=seed, image_prompt=image_prompt)


@app.post("/api/songs/{song_id}/inspire/url")
def api_inspire_url(song_id: int, payload: dict = Body(...)):
    song = _song_for_ai(song_id)
    url = (payload or {}).get("url", "")
    seed = (payload or {}).get("seed") or None
    return inspire_mod.inspire_from_url(url, song=song, user_seed=seed)


@app.post("/api/songs/{song_id}/inspire/upload")
async def api_inspire_upload(
    song_id: int,
    seed: str = Query(""),
    file: UploadFile = File(...),
):
    song = _song_for_ai(song_id)
    data = await file.read()
    if not data:
        raise HTTPException(400, "empty upload")
    return inspire_mod.inspire_from_image_bytes(data, song=song, user_seed=seed or None)


@app.post("/api/inspire/asset/{asset_id}")
def api_inspire_asset(asset_id: int, payload: dict = Body({})):
    """Use an already-indexed asset from myspot/assets/ as the inspiration source."""
    asset = _conn.execute(
        "SELECT id, kind, file_path FROM assets WHERE id=?", (asset_id,)
    ).fetchone()
    if asset is None:
        raise HTTPException(404, "asset not found")
    if asset["kind"] != "image":
        raise HTTPException(400, "asset is not an image")
    song = None
    if (payload or {}).get("song_id"):
        song = _song_for_ai(int(payload["song_id"]))
    seed = (payload or {}).get("seed") or None
    try:
        with open(asset["file_path"], "rb") as f:
            data = f.read()
    except OSError as e:
        raise HTTPException(500, f"asset read failed: {e}")
    return inspire_mod.inspire_from_image_bytes(data, song=song, user_seed=seed)


@app.post("/api/songs/{song_id}/gens/generate")
def gen_sync(song_id: int, payload: dict = Body(...)):
    """Synchronously call a tool and persist the resulting gen."""
    tool = (payload or {}).get("tool", "")
    prompt = (payload or {}).get("prompt") or ""
    aspect = (payload or {}).get("aspect", "square")
    if not tool:
        raise HTTPException(400, "tool required")
    s = _song_for_ai(song_id)
    if not prompt:
        excerpt = " / ".join(l["text"] for l in (s.get("lyrics") or [])[:8])
        prompt = build_default_prompt(s, excerpt)

    with _db_lock:
        cur = _conn.execute(
            """INSERT INTO gens(song_id, kind, tool, prompt, status)
               VALUES(?,?,?,?,?)""",
            (song_id, "image", tool, prompt, "running"),
        )
        gen_id = cur.lastrowid

    result = ai_generate_image(tool, prompt, song_id, aspect=aspect)

    with _db_lock:
        if "error" in result:
            _conn.execute(
                "UPDATE gens SET status='failed', error=? WHERE id=?",
                (result["error"], gen_id),
            )
            return {"id": gen_id, "error": result["error"]}
        _conn.execute(
            "UPDATE gens SET status='completed', file_path=?, model_version=? WHERE id=?",
            (result["file_path"], result.get("model_version"), gen_id),
        )
    return {"id": gen_id, "file_path": result["file_path"], "tool": tool}


@app.post("/api/songs/{song_id}/gens/enqueue")
def gen_enqueue(song_id: int, payload: dict = Body(...)):
    tool = (payload or {}).get("tool", "")
    if not tool:
        raise HTTPException(400, "tool required")
    s = _conn.execute("SELECT id FROM songs WHERE id=?", (song_id,)).fetchone()
    if not s:
        raise HTTPException(404, "song not found")
    gen_id = job_queue.enqueue(_conn, song_id, tool)
    job_queue.start()
    return {"gen_id": gen_id, "tool": tool, "status": "pending"}


@app.post("/api/batch")
def batch_fill(payload: dict = Body(...)):
    """Enqueue jobs for every song that lacks a completed gen of the given tool.

    Body: {tool: 'nano-banana'|'grok', account?: str, limit?: int}
    """
    tool = (payload or {}).get("tool", "")
    if not tool:
        raise HTTPException(400, "tool required")
    account = (payload or {}).get("account")
    limit = int((payload or {}).get("limit", 50))

    where = ["NOT EXISTS (SELECT 1 FROM gens g WHERE g.song_id=s.id AND g.tool=? AND g.status='completed')"]
    args: list = [tool]
    if account:
        where.append("s.account=?")
        args.append(account)
    sql = f"SELECT s.id FROM songs s WHERE {' AND '.join(where)} ORDER BY s.id LIMIT ?"
    args.append(limit)
    rows = _conn.execute(sql, args).fetchall()

    enqueued = []
    for r in rows:
        gen_id = job_queue.enqueue(_conn, r["id"], tool)
        enqueued.append({"song_id": r["id"], "gen_id": gen_id})
    job_queue.start()
    return {"enqueued": len(enqueued), "items": enqueued}


@app.get("/api/jobs")
def list_jobs(
    status: str | None = None,
    limit: int = Query(60, ge=1, le=500),
):
    where = []
    args: list = []
    if status:
        where.append("j.status = ?")
        args.append(status)
    sql = f"""SELECT j.id, j.song_id, s.title, j.tool, j.status, j.error,
                     j.created_at, j.started_at, j.finished_at,
                     j.gen_id, g.file_path
              FROM jobs j JOIN songs s ON s.id=j.song_id
              LEFT JOIN gens g ON g.id=j.gen_id
              {'WHERE ' + ' AND '.join(where) if where else ''}
              ORDER BY j.id DESC LIMIT ?"""
    args.append(limit)
    rows = _conn.execute(sql, args).fetchall()
    summary = _rows(
        _conn.execute(
            "SELECT status, COUNT(*) AS n FROM jobs GROUP BY status"
        ).fetchall()
    )
    return {"items": _rows(rows), "summary": summary}


@app.delete("/api/jobs")
def clear_completed_jobs():
    with _db_lock:
        _conn.execute("DELETE FROM jobs WHERE status IN ('completed','failed')")
    return {"ok": True}


# ----------------------------- Export -------------------------------

@app.post("/api/songs/{song_id}/auto")
def auto_pipeline(song_id: int, payload: dict = Body({})):
    """One-click cheapest-free pipeline:
        1. Enhance prompt via best available text model (Gemini free → Groq/Cerebras fast → DeepSeek paid)
        2. Generate N images via best available image tool (Pollinations always)
        3. Optionally animate first image via best available video tool

    Body: {count?: int (default 4), animate?: bool (default false), seed?: str}
    """
    song = _song_for_ai(song_id)
    count = max(1, min(8, int((payload or {}).get("count", 4))))
    animate = bool((payload or {}).get("animate", False))
    user_seed = (payload or {}).get("seed", "")

    out = {"steps": [], "image_gen_ids": [], "video_gen_id": None}

    # Step 1: enhance prompt
    text_model = auto_text_model()
    img_tool = auto_image_tool()
    if not img_tool:
        return {"error": "No image tool available. Pollinations should always work — check network."}

    if text_model:
        enhance_result = ai_enhance_prompt(text_model, song, user_seed=user_seed)
        if "error" in enhance_result:
            out["steps"].append({"step": "enhance", "model": text_model, "error": enhance_result["error"]})
            prompt_text = song.get("prompt") or song["title"]
        else:
            prompt_text = enhance_result["prompt"]
            out["steps"].append({"step": "enhance", "model": enhance_result.get("model_version", text_model), "ok": True})
    else:
        # Fallback: build basic prompt from song meta
        excerpt = " / ".join(l["text"] for l in (song.get("lyrics") or [])[:6])
        prompt_text = f'A cinematic music video frame for "{song["title"]}". Genre: {song.get("genre") or "unspecified"}. Mood: {excerpt or "atmospheric"}. 16:9, painterly.'
        out["steps"].append({"step": "enhance", "skipped": "no text model"})

    out["prompt"] = prompt_text

    # Step 2: generate N images in parallel via the picked tool
    out["steps"].append({"step": "image-gen", "tool": img_tool, "count": count})
    for _ in range(count):
        with _db_lock:
            cur = _conn.execute(
                """INSERT INTO gens(song_id, kind, tool, prompt, status)
                   VALUES(?,?,?,?,?)""",
                (song_id, "image", img_tool, prompt_text, "running"),
            )
            gen_id = cur.lastrowid
        result = ai_generate_image(img_tool, prompt_text, song_id)
        with _db_lock:
            if "error" in result:
                _conn.execute(
                    "UPDATE gens SET status='failed', error=? WHERE id=?",
                    (result["error"], gen_id),
                )
            else:
                _conn.execute(
                    "UPDATE gens SET status='completed', file_path=?, model_version=? WHERE id=?",
                    (result["file_path"], result.get("model_version"), gen_id),
                )
                out["image_gen_ids"].append(gen_id)

    # Step 3: optional animate
    if animate and out["image_gen_ids"]:
        vid_tool = auto_video_tool()
        if vid_tool:
            src_id = out["image_gen_ids"][0]
            src_row = _conn.execute(
                "SELECT file_path FROM gens WHERE id=?", (src_id,)
            ).fetchone()
            if src_row and src_row["file_path"] and Path(src_row["file_path"]).exists():
                with open(src_row["file_path"], "rb") as f:
                    img_bytes = f.read()
                with _db_lock:
                    cur = _conn.execute(
                        """INSERT INTO gens(song_id, kind, tool, prompt, parent_gen_id, status)
                           VALUES(?,?,?,?,?,?)""",
                        (song_id, "video", vid_tool, prompt_text, src_id, "running"),
                    )
                    vid_gen_id = cur.lastrowid
                vresult = ai_animate_image(vid_tool, img_bytes, prompt_text, song_id)
                with _db_lock:
                    if "error" in vresult:
                        _conn.execute(
                            "UPDATE gens SET status='failed', error=? WHERE id=?",
                            (vresult["error"], vid_gen_id),
                        )
                        out["steps"].append({"step": "animate", "tool": vid_tool, "error": vresult["error"]})
                    else:
                        _conn.execute(
                            "UPDATE gens SET status='completed', file_path=?, model_version=? WHERE id=?",
                            (vresult["file_path"], vresult.get("model_version"), vid_gen_id),
                        )
                        out["video_gen_id"] = vid_gen_id
                        out["steps"].append({"step": "animate", "tool": vid_tool, "ok": True})
        else:
            out["steps"].append({"step": "animate", "skipped": "no HF_TOKEN — use Kling handoff manually"})

    return out


@app.post("/api/gens/{gen_id}/animate")
def animate_gen(gen_id: int, payload: dict = Body({})):
    """Image-to-video on a completed image gen. Adds a new gen of kind=video."""
    src = _conn.execute(
        "SELECT id, song_id, kind, file_path, prompt FROM gens WHERE id=?", (gen_id,)
    ).fetchone()
    if src is None:
        raise HTTPException(404, "gen not found")
    if src["kind"] != "image":
        raise HTTPException(400, "can only animate image gens")
    if not src["file_path"] or not Path(src["file_path"]).exists():
        raise HTTPException(404, "source image file missing")

    tool = (payload or {}).get("tool", "hf-ltx-video")
    motion_prompt = (payload or {}).get("prompt") or src["prompt"] or "subtle ambient motion, drift, atmospheric"

    with open(src["file_path"], "rb") as f:
        img_bytes = f.read()

    with _db_lock:
        cur = _conn.execute(
            """INSERT INTO gens(song_id, kind, tool, prompt, parent_gen_id, status)
               VALUES(?,?,?,?,?,?)""",
            (src["song_id"], "video", tool, motion_prompt, gen_id, "running"),
        )
        new_gen_id = cur.lastrowid

    result = ai_animate_image(tool, img_bytes, motion_prompt, src["song_id"])
    with _db_lock:
        if "error" in result:
            _conn.execute(
                "UPDATE gens SET status='failed', error=? WHERE id=?",
                (result["error"], new_gen_id),
            )
            return {"id": new_gen_id, "error": result["error"]}
        _conn.execute(
            "UPDATE gens SET status='completed', file_path=?, model_version=? WHERE id=?",
            (result["file_path"], result.get("model_version"), new_gen_id),
        )
    return {"id": new_gen_id, "file_path": result["file_path"], "tool": tool, "kind": "video"}


@app.post("/api/songs/{song_id}/export")
def export_song(song_id: int):
    s = _conn.execute(
        "SELECT id, mp3_path, duration FROM songs WHERE id=?", (song_id,)
    ).fetchone()
    if s is None:
        raise HTTPException(404, "song not found")
    if not s["mp3_path"]:
        raise HTTPException(400, "no mp3 for this song — it only has a video render")
    gens = _rows(
        _conn.execute(
            """SELECT id, kind, file_path FROM gens
               WHERE song_id=? AND status='completed' AND file_path IS NOT NULL
                     AND tool != 'export'
               ORDER BY id""",
            (song_id,),
        ).fetchall()
    )
    result = render_slideshow(song_id, s["mp3_path"], s["duration"] or 0, gens)

    # If render succeeded, register the MP4 as a gen so it shows in the media tray
    # under Gens (output) and can be picked / deleted like any other clip.
    if "file_path" in result and result.get("file_path"):
        with _db_lock:
            cur = _conn.execute(
                """INSERT INTO gens(song_id, kind, tool, prompt, file_path, status)
                   VALUES(?,?,?,?,?,?)""",
                (song_id, "video", "export", f"slideshow render of {result.get('visuals_used', 0)} clips",
                 result["file_path"], "completed"),
            )
            result["gen_id"] = cur.lastrowid
    return result


@app.get("/media/export/{song_id}")
def media_export(song_id: int):
    out = EXPORTS_DIR / f"song_{song_id}.mp4"
    if not out.exists():
        raise HTTPException(404, "export not yet rendered")
    return FileResponse(out, media_type="video/mp4", filename=f"song_{song_id}.mp4")


@app.post("/api/songs/{song_id}/lyrics/export")
def export_lyrics(song_id: int):
    s = _conn.execute(
        "SELECT id, title, mp3_path, duration, jpg_path FROM songs WHERE id=?", (song_id,)
    ).fetchone()
    if s is None:
        raise HTTPException(404, "song not found")
    if not s["mp3_path"]:
        raise HTTPException(400, "no mp3 for this song — it only has a video render")
    lyrics = _rows(
        _conn.execute(
            "SELECT idx, text, section FROM lyric_lines WHERE song_id=? ORDER BY idx",
            (song_id,),
        ).fetchall()
    )

    bg = None
    gen_bg = _conn.execute(
        """SELECT file_path FROM gens
           WHERE song_id=? AND kind='image' AND status='completed' AND file_path IS NOT NULL
           ORDER BY id LIMIT 1""",
        (song_id,),
    ).fetchone()
    if gen_bg and gen_bg["file_path"] and Path(gen_bg["file_path"]).exists():
        bg = gen_bg["file_path"]
    elif s["jpg_path"] and Path(s["jpg_path"]).exists():
        bg = s["jpg_path"]

    result = render_lyric_video(
        song_id,
        s["title"] or f"song {song_id}",
        s["mp3_path"],
        s["duration"] or 0,
        lyrics,
        background_path=bg,
    )
    if "file_path" in result and result.get("file_path"):
        with _db_lock:
            cur = _conn.execute(
                """INSERT INTO gens(song_id, kind, tool, prompt, file_path, status)
                   VALUES(?,?,?,?,?,?)""",
                (
                    song_id,
                    "video",
                    "lyric-export",
                    f"lyric video render of {result.get('line_count', 0)} lines",
                    result["file_path"],
                    "completed",
                ),
            )
            result["gen_id"] = cur.lastrowid
    return result


@app.get("/media/lyrics-export/{song_id}")
def media_lyrics_export(song_id: int):
    out = EXPORTS_DIR / f"song_{song_id}_lyrics.mp4"
    if not out.exists():
        raise HTTPException(404, "lyric export not yet rendered")
    return FileResponse(out, media_type="video/mp4", filename=f"song_{song_id}_lyrics.mp4")


@app.post("/api/songs/{song_id}/gens/from_asset/{asset_id}")
def attach_asset_as_gen(song_id: int, asset_id: int):
    """Reuse an existing asset (image/video) as a song's visual without copying it."""
    song = _conn.execute("SELECT id FROM songs WHERE id=?", (song_id,)).fetchone()
    asset = _conn.execute(
        "SELECT id, kind, file_path FROM assets WHERE id=?", (asset_id,)
    ).fetchone()
    if not song:
        raise HTTPException(404, "song not found")
    if not asset:
        raise HTTPException(404, "asset not found")
    with _db_lock:
        cur = _conn.execute(
            """INSERT INTO gens(song_id, kind, tool, prompt, file_path, status)
               VALUES(?,?,?,?,?,?)""",
            (song_id, asset["kind"], "asset", "", asset["file_path"], "completed"),
        )
        gen_id = cur.lastrowid
    return {"id": gen_id, "file_path": asset["file_path"]}


@app.delete("/api/gens/{gen_id}")
def delete_gen(gen_id: int):
    row = _conn.execute("SELECT file_path FROM gens WHERE id=?", (gen_id,)).fetchone()
    if row is None:
        raise HTTPException(404, "gen not found")
    fp = row["file_path"]
    with _db_lock:
        _conn.execute("DELETE FROM gens WHERE id=?", (gen_id,))
    if fp and Path(fp).exists():
        try:
            Path(fp).unlink()
        except OSError:
            pass
    return {"ok": True}


# ----------------------------- Assets -------------------------------

@app.get("/api/assets")
def list_assets(
    folder: str | None = None,
    kind: str | None = None,
    limit: int = Query(120, ge=1, le=500),
    offset: int = Query(0, ge=0),
):
    where = []
    args: list = []
    if folder:
        where.append("folder = ?")
        args.append(folder)
    if kind:
        where.append("kind = ?")
        args.append(kind)
    sql = f"""SELECT id, kind, file_path, folder, width, height, duration, phash
              FROM assets {'WHERE ' + ' AND '.join(where) if where else ''}
              ORDER BY id DESC LIMIT ? OFFSET ?"""
    args.extend([limit, offset])
    rows = _conn.execute(sql, args).fetchall()
    total = _conn.execute(
        f"SELECT COUNT(*) FROM assets {'WHERE ' + ' AND '.join(where) if where else ''}",
        args[:-2] if where else [],
    ).fetchone()[0]
    return {"items": _rows(rows), "total": total}


@app.get("/api/asset_folders")
def asset_folders():
    rows = _conn.execute(
        "SELECT folder, COUNT(*) AS n FROM assets GROUP BY folder ORDER BY n DESC"
    ).fetchall()
    out = _rows(rows)
    # Inject synthetic "_gens" folder so the sidebar can offer the gens output dir
    gens_n = _conn.execute(
        "SELECT COUNT(*) FROM gens WHERE status='completed' AND file_path IS NOT NULL"
    ).fetchone()[0]
    out.insert(0, {"folder": "_gens", "n": gens_n, "synthetic": True})
    return out


@app.get("/api/media_roots")
def media_roots():
    return {
        "assets_dir": _safe_path(str(config.ASSETS_DIR)),
        "gens_dir": _safe_path(str(GENS_DIR)),
        "exports_dir": _safe_path(str(EXPORTS_DIR)),
    }


@app.get("/api/gens_browse")
def gens_browse(
    limit: int = Query(120, ge=1, le=500),
    offset: int = Query(0, ge=0),
):
    """Browse all completed gens across all songs — used by the media tray."""
    rows = _conn.execute(
        """SELECT g.id, g.song_id, s.title AS song_title, g.kind, g.tool,
                  g.file_path, g.created_at, g.prompt
           FROM gens g JOIN songs s ON s.id = g.song_id
           WHERE g.status='completed' AND g.file_path IS NOT NULL
           ORDER BY g.id DESC LIMIT ? OFFSET ?""",
        (limit, offset),
    ).fetchall()
    total = _conn.execute(
        "SELECT COUNT(*) FROM gens WHERE status='completed' AND file_path IS NOT NULL"
    ).fetchone()[0]
    return {"items": _rows(rows), "total": total}


# ----------------------------- Media serving ------------------------

def _under(p: str, allowed_dirs: list[Path]) -> bool:
    try:
        rp = Path(p).resolve()
    except OSError:
        return False
    for d in allowed_dirs:
        try:
            resolved_dir = d.resolve()
            # Check if path is under allowed directory (case-insensitive on Windows)
            if str(rp).lower().startswith(str(resolved_dir).lower()):
                return True
            # Also try the original relative_to check as fallback
            rp.relative_to(resolved_dir)
            return True
        except ValueError:
            continue
    return False


# Computed per request (not at import) so that changing the library folders in
# Settings takes effect immediately — a frozen list would 403 every file in the
# newly-configured library until the server was restarted.
def _media_roots() -> list[Path]:
    return [config.SUNO_LIBRARY, config.ASSETS_DIR, GENS_DIR, EXPORTS_DIR,
        Path("L:/Media/Audio/suno_library"),
    ]


def _live_ref_roots() -> list[Path]:
    lib = config.SUNO_LIBRARY
    return _media_roots() + [
        Path("L:/Media/Audio/suno/albumart"),
        Path("L:/Media/Audio/suno_library"),
        # Add subdirectories of SUNO_LIBRARY to ensure image access
        *(lib.glob("*/") if lib.exists() else []),
    ]


@app.get("/media/live_board/{board_id:path}/ref/{idx}")
def media_live_board_ref(board_id: str, idx: int):
    board_dir = _live_board_dir(board_id)
    shotlist = board_dir / "shotlist.md"
    if not shotlist.exists():
        raise HTTPException(404, "shotlist not found")
    refs = _parse_live_board_markdown(shotlist).get("reference_art") or []
    if idx < 0 or idx >= len(refs):
        raise HTTPException(404, "reference not found")
    path = refs[idx]
    if not _under(path, _live_ref_roots()):
        raise HTTPException(403, "forbidden")
    fp = Path(path)
    if not fp.exists():
        raise HTTPException(404, "reference missing")
    return FileResponse(fp)


def _serve_media_file(request: Request, path: str, media_type=None, cache=None):
    """Serve a file with HTTP Range support so <audio>/<video> can seek.

    Starlette's FileResponse isn't emitting 206s for Range requests in this
    build, which makes the scrubber unable to seek. Handle Range explicitly:
    a `Range: bytes=start-end` request gets a 206 with just that byte slice."""
    p = Path(path)
    try:
        file_size = p.stat().st_size
    except OSError:
        raise HTTPException(404, "file not found")

    base_headers = {"Accept-Ranges": "bytes"}
    if cache:
        base_headers["Cache-Control"] = cache

    range_header = request.headers.get("range")
    m = re.match(r"\s*bytes\s*=\s*(\d*)\s*-\s*(\d*)", range_header or "")
    if not range_header or not m or (not m.group(1) and not m.group(2)):
        return FileResponse(path, media_type=media_type, headers=base_headers)

    start_s, end_s = m.group(1), m.group(2)
    if start_s == "":                       # suffix range: final N bytes
        start = max(0, file_size - int(end_s))
        end = file_size - 1
    else:
        start = int(start_s)
        end = int(end_s) if end_s else file_size - 1
    end = min(end, file_size - 1)

    if start > end or start >= file_size:
        return JSONResponse(
            {"error": "range not satisfiable"},
            status_code=416,
            headers={**base_headers, "Content-Range": f"bytes */{file_size}"},
        )

    length = end - start + 1

    def _stream(chunk_size=64 * 1024):
        with open(path, "rb") as f:
            f.seek(start)
            remaining = length
            while remaining > 0:
                data = f.read(min(chunk_size, remaining))
                if not data:
                    break
                remaining -= len(data)
                yield data

    return StreamingResponse(
        _stream(),
        status_code=206,
        media_type=media_type or "application/octet-stream",
        headers={
            **base_headers,
            "Content-Range": f"bytes {start}-{end}/{file_size}",
            "Content-Length": str(length),
        },
    )


@app.get("/media/audio/{song_id}")
def media_audio(song_id: int, request: Request):
    row = _conn.execute(
        "SELECT mp3_path, video_path FROM songs WHERE id=?", (song_id,)
    ).fetchone()
    if row is None or not (row["mp3_path"] or row["video_path"]):
        raise HTTPException(404, "audio not found")

    mp3_path = row["mp3_path"] if row["mp3_path"] and os.path.exists(row["mp3_path"]) else None
    video_path = row["video_path"] if row["video_path"] and os.path.exists(row["video_path"]) else None

    if mp3_path:
        path, media_type = mp3_path, "audio/mpeg"
    elif video_path:
        path, media_type = video_path, "video/mp4"
    else:
        raise HTTPException(404, "audio file missing")

    if not _under(path, _media_roots()):
        raise HTTPException(403, "forbidden")
    return _serve_media_file(request, path, media_type=media_type)


@app.get("/media/video/{song_id}")
def media_video(song_id: int, request: Request):
    row = _conn.execute(
        "SELECT video_path FROM songs WHERE id=?", (song_id,)
    ).fetchone()
    if row is None or not row["video_path"]:
        raise HTTPException(404, "video not found")
    path = row["video_path"]
    if not os.path.exists(path):
        raise HTTPException(404, "video file missing")
    if not _under(path, _media_roots()):
        raise HTTPException(403, "forbidden")
    return _serve_media_file(request, path, media_type="video/mp4")


@app.get("/media/cover/{song_id}")
def media_cover(song_id: int):
    row = _conn.execute(
        "SELECT jpg_path, video_path FROM songs WHERE id=?", (song_id,)
    ).fetchone()
    if row is None or not (row["jpg_path"] or row["video_path"]):
        raise HTTPException(404, "cover not found")

    # 1. Primary: Serve companion JPG if it exists
    if row["jpg_path"] and os.path.exists(row["jpg_path"]):
        if not _under(row["jpg_path"], _media_roots()):
            raise HTTPException(403, "forbidden")
        resp = FileResponse(row["jpg_path"])
        resp.headers["Cache-Control"] = "public, max-age=86400"
        return resp

    # 2. Fallback: If video render exists, extract/cache poster frame via ffmpeg
    if row["video_path"] and os.path.exists(row["video_path"]):
        if not _under(row["video_path"], _media_roots()):
            raise HTTPException(403, "forbidden")
        thumbs_dir = DATA_DIR / "thumbs"
        thumbs_dir.mkdir(parents=True, exist_ok=True)
        thumb_path = thumbs_dir / f"song_{song_id}.jpg"
        if not thumb_path.exists():
            import subprocess
            try:
                subprocess.run(
                    [
                        "ffmpeg", "-y", "-ss", "00:00:01", "-i", row["video_path"],
                        "-vframes", "1", "-q:v", "2", str(thumb_path)
                    ],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=10,
                )
            except Exception:
                pass
            if not thumb_path.exists():
                try:
                    subprocess.run(
                        [
                            "ffmpeg", "-y", "-ss", "00:00:00", "-i", row["video_path"],
                            "-vframes", "1", "-q:v", "2", str(thumb_path)
                        ],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        timeout=10,
                    )
                except Exception:
                    pass
        if thumb_path.exists():
            resp = FileResponse(str(thumb_path))
            resp.headers["Cache-Control"] = "public, max-age=86400"
            return resp

    raise HTTPException(404, "cover not found")



@app.get("/media/asset/{asset_id}")
def media_asset(asset_id: int):
    row = _conn.execute("SELECT file_path, kind FROM assets WHERE id=?", (asset_id,)).fetchone()
    if row is None or not row["file_path"]:
        raise HTTPException(404, "asset not found")
    if not _under(row["file_path"], _media_roots()):
        raise HTTPException(403, "forbidden")
    return FileResponse(row["file_path"])


@app.get("/media/gen/{gen_id}")
def media_gen(gen_id: int):
    row = _conn.execute("SELECT file_path FROM gens WHERE id=?", (gen_id,)).fetchone()
    if row is None or not row["file_path"]:
        raise HTTPException(404, "gen not found")
    if not _under(row["file_path"], _media_roots()):
        raise HTTPException(403, "forbidden")
    return FileResponse(row["file_path"])


@app.get("/media/radio_voice/{show_id}/{filename}")
def media_radio_voice(show_id: str, filename: str, request: Request):
    safe_show_id = "".join(ch for ch in show_id if ch.isalnum() or ch in "-_")
    safe_filename = "".join(ch for ch in filename if ch.isalnum() or ch in ".-_")
    voice_path = RADIO_SHOWS_DIR / safe_show_id / "voice" / safe_filename
    if not voice_path.exists():
        raise HTTPException(404, "voice clip not found")
    media_type = "audio/mpeg" if safe_filename.endswith(".mp3") else "audio/wav"
    return _serve_media_file(request, str(voice_path), media_type=media_type)


# ----------------------------- Maintenance --------------------------

_reindex_state = {"running": False, "last_result": None, "scope": None, "progress": 0}


def _reindex_runner(scope: str = "all"):
    _reindex_state["running"] = True
    _reindex_state["scope"] = scope
    _reindex_state["progress"] = 0

    def _progress(n):
        _reindex_state["progress"] = n

    try:
        _reindex_state["last_result"] = full_reindex(
            verbose=False, scope=scope, progress=_progress)
    finally:
        _reindex_state["running"] = False


@app.post("/api/reindex")
def reindex_endpoint():
    if _reindex_state["running"]:
        return {"ok": False, "running": True, "message": "reindex already in progress"}
    threading.Thread(target=_reindex_runner, daemon=True).start()
    return {"ok": True, "running": True}


@app.get("/api/reindex/status")
def reindex_status():
    return _reindex_state


@app.post("/api/repair-art")
def repair_art():
    """Fix blurry album art in two passes:
    1. For songs with suno_id: copy high-res local_art from suno_meta.db to jpg_path.
    2. For versioned songs with no suno_id: copy base song's high-res art to their jpg_path.
    Overwrites in-place — no reindex needed.
    """
    import sqlite3 as _sqlite3
    import shutil
    try:
        from PIL import Image as _Image
        def _dim(p):
            try:
                w, h = _Image.open(p).size
                return min(w, h)
            except Exception:
                return 0
    except ImportError:
        def _dim(p):
            return 9999  # can't check; assume ok

    from .config import SUNO_META_DB
    MIN_GOOD = 512

    copied_via_suno = 0
    copied_via_base = 0
    skipped = 0

    # --- Pass 1: suno_id match ---
    if SUNO_META_DB.exists():
        sconn = _sqlite3.connect(str(SUNO_META_DB))
        sconn.row_factory = _sqlite3.Row
        # Build map: suno_id -> high-res local_art path
        suno_art: dict[str, Path] = {}
        for row in sconn.execute("SELECT id, local_art FROM songs WHERE local_art IS NOT NULL AND art_low_res=0").fetchall():
            p = Path(row["local_art"])
            if p.exists() and _dim(p) >= MIN_GOOD:
                suno_art[row["id"]] = p
        sconn.close()

        blurry_with_id = _conn.execute(
            "SELECT id, suno_id, jpg_path FROM songs WHERE suno_id IS NOT NULL AND jpg_path IS NOT NULL"
        ).fetchall()
        for row in blurry_with_id:
            jp = Path(row["jpg_path"])
            if not jp.exists():
                continue
            if _dim(jp) >= MIN_GOOD:
                continue
            src = suno_art.get(row["suno_id"])
            if src and src != jp:
                try:
                    shutil.copy2(str(src), str(jp))
                    copied_via_suno += 1
                except Exception:
                    skipped += 1
            else:
                skipped += 1

    # --- Pass 2: base_title propagation for versioned songs with no suno_id ---
    # Build map: base_title -> best high-res jpg_path among songs in myspot
    base_art: dict[str, Path] = {}
    for row in _conn.execute("SELECT base_title, jpg_path FROM songs WHERE jpg_path IS NOT NULL").fetchall():
        p = Path(row["jpg_path"])
        if not p.exists():
            continue
        d = _dim(p)
        existing = base_art.get(row["base_title"])
        if existing is None or d > _dim(existing):
            if d >= MIN_GOOD:
                base_art[row["base_title"]] = p

    no_id_blurry = _conn.execute(
        "SELECT id, base_title, jpg_path FROM songs WHERE suno_id IS NULL AND jpg_path IS NOT NULL"
    ).fetchall()
    for row in no_id_blurry:
        jp = Path(row["jpg_path"])
        if not jp.exists():
            continue
        if _dim(jp) >= MIN_GOOD:
            continue
        src = base_art.get(row["base_title"])
        if src and src != jp:
            try:
                shutil.copy2(str(src), str(jp))
                copied_via_base += 1
            except Exception:
                skipped += 1
        else:
            skipped += 1

    return {
        "ok": True,
        "copied_via_suno_id": copied_via_suno,
        "copied_via_base_title": copied_via_base,
        "skipped": skipped,
    }


@app.post("/api/clear-blurry-art")
def clear_blurry_art(threshold: int = Query(512)):
    """Delete jpg files smaller than threshold px and null out jpg_path in the DB.
    Frontend will show a gradient placeholder instead.
    """
    try:
        from PIL import Image as _Image
        def _dim(p):
            try:
                w, h = _Image.open(p).size
                return min(w, h)
            except Exception:
                return 9999
    except ImportError:
        return {"ok": False, "error": "Pillow not installed"}

    rows = _conn.execute(
        "SELECT id, jpg_path FROM songs WHERE jpg_path IS NOT NULL"
    ).fetchall()

    deleted = 0
    skipped = 0
    for row in rows:
        p = Path(row["jpg_path"])
        if not p.exists():
            continue
        if _dim(p) >= threshold:
            skipped += 1
            continue
        try:
            p.unlink()
        except Exception:
            pass
        with _db_lock:
            _conn.execute("UPDATE songs SET jpg_path=NULL WHERE id=?", (row["id"],))
        deleted += 1

    with _db_lock:
        _conn.commit()

    return {"ok": True, "deleted": deleted, "skipped": skipped, "threshold_px": threshold}


@app.get("/api/stats")
def stats():
    g = _conn.execute
    return {
        "songs": g("SELECT COUNT(*) FROM songs").fetchone()[0],
        "videos": g(
            "SELECT COUNT(*) FROM songs s WHERE s.video_path IS NOT NULL OR EXISTS("
            "SELECT 1 FROM gens g WHERE g.song_id = s.id AND g.status='completed' "
            "AND (g.kind='video' OR g.file_path LIKE '%.mp4' OR g.file_path LIKE '%.webm'))"
        ).fetchone()[0],
        "lyric_lines": g("SELECT COUNT(*) FROM lyric_lines").fetchone()[0],
        "relationships": g("SELECT COUNT(*) FROM relationships").fetchone()[0],
        "assets": g("SELECT COUNT(*) FROM assets").fetchone()[0],
        "gens": g("SELECT COUNT(*) FROM gens").fetchone()[0],
        "accounts": g("SELECT COUNT(DISTINCT account) FROM songs").fetchone()[0],
        "with_cache": g("SELECT COUNT(*) FROM songs WHERE suno_id IS NOT NULL").fetchone()[0],
    }


# ----------------------------- Chrome extension bridge --------------

_extension_state = {"current_song_id": None, "set_at": None}


@app.post("/api/extension/current-song-set")
def ext_set_current_song(payload: dict = Body(...)):
    """Frontend tells the backend which song is currently open. The Chrome
    extension reads this to pick the attach target for right-click image sends."""
    sid = (payload or {}).get("song_id")
    if sid is None:
        _extension_state["current_song_id"] = None
        _extension_state["set_at"] = None
        return {"ok": True, "cleared": True}
    try: sid = int(sid)
    except (TypeError, ValueError): raise HTTPException(400, "song_id must be int or null")
    row = _conn.execute("SELECT id FROM songs WHERE id=?", (sid,)).fetchone()
    if row is None:
        raise HTTPException(404, "song not found")
    _extension_state["current_song_id"] = sid
    import datetime as _dt
    _extension_state["set_at"] = _dt.datetime.utcnow().isoformat()
    return {"ok": True, "song_id": sid}


@app.get("/api/extension/current-song")
def ext_get_current_song():
    sid = _extension_state.get("current_song_id")
    if not sid:
        return {"song": None}
    song = _conn.execute(
        "SELECT id, title, base_title, version, account FROM songs WHERE id=?",
        (sid,),
    ).fetchone()
    return {"song": _row(song), "set_at": _extension_state.get("set_at")}


@app.post("/api/extension/import-image")
async def ext_import_image(payload: dict = Body(...)):
    """Fetch an image (or video) URL and save it. If attach_to_current is true
    AND a current song is set, attach as a gen on that song. Otherwise save as
    a gen with kind=image and song_id=<current_song_id or 0> for browse-only."""
    url = (payload or {}).get("url", "").strip()
    if not url or not url.startswith(("http://", "https://")):
        raise HTTPException(400, "url required (http/https)")
    attach = bool((payload or {}).get("attach_to_current", False))
    source_url = (payload or {}).get("source_url")

    import httpx
    try:
        with httpx.Client(timeout=60, follow_redirects=True,
                          headers={"User-Agent": "myspot-extension/0.1"}) as c:
            r = c.get(url)
            r.raise_for_status()
            data = r.content
            ct = (r.headers.get("content-type") or "").split(";")[0]
    except httpx.HTTPStatusError as e:
        return {"error": f"Fetch HTTP {e.response.status_code}"}
    except Exception as e:
        return {"error": f"Fetch failed: {type(e).__name__}: {e}"}

    if not data or len(data) < 256:
        return {"error": f"Empty/invalid response (size={len(data)})"}

    is_video = ct.startswith("video/") or url.lower().endswith((".mp4", ".webm", ".mov"))
    is_image = ct.startswith("image/") or url.lower().endswith((".jpg", ".jpeg", ".png", ".webp", ".gif"))
    if not (is_image or is_video):
        return {"error": f"URL did not return image/video (ct={ct})"}

    kind = "video" if is_video else "image"
    suffix = "." + (ct.split("/")[1] if "/" in ct else ("mp4" if is_video else "jpg"))
    suffix = suffix.replace(".jpeg", ".jpg")[:5]
    if suffix not in (".jpg", ".png", ".webp", ".gif", ".mp4", ".webm", ".mov"):
        suffix = ".bin"

    GENS_DIR.mkdir(parents=True, exist_ok=True)
    import time as _time
    target_song_id = _extension_state.get("current_song_id") if attach else None
    fname = f"song{target_song_id or 0}_{int(_time.time()*1000)}_extension{suffix}"
    out = GENS_DIR / fname
    out.write_bytes(data)
    out_path = str(out).replace("\\", "/")

    result = {"ok": True, "file_path": out_path, "kind": kind, "size": len(data)}

    if attach and target_song_id:
        with _db_lock:
            cur = _conn.execute(
                """INSERT INTO gens(song_id, kind, tool, prompt, file_path, status)
                   VALUES(?,?,?,?,?,?)""",
                (target_song_id, kind, "extension", source_url or "", out_path, "completed"),
            )
            gen_id = cur.lastrowid
        result["attached_to_song_id"] = target_song_id
        result["gen_id"] = gen_id
    else:
        # Index as a free-floating asset under a synthetic _extension folder so
        # it shows up in the media tray.
        with _db_lock:
            cur = _conn.execute(
                """INSERT INTO assets(kind, file_path, folder)
                   VALUES(?,?,?)""",
                (kind, out_path, "_extension"),
            )
            asset_id = cur.lastrowid
        result["asset_id"] = asset_id

    return result


# ----------------------------- SSE stub -----------------------------

@app.get("/api/events")
async def events():
    async def gen():
        yield ": connected\n\n"
        while True:
            await asyncio.sleep(15)
            yield ": ping\n\n"
    return StreamingResponse(gen(), media_type="text/event-stream")


# ----------------------------- Frontend -----------------------------

class _NoCacheStaticFiles(StaticFiles):
    """Serve static assets with revalidation so edited JS/CSS never get stuck
    behind a stale browser cache. The `?v=` query strings alone don't force a
    refetch; `no-cache` makes the browser revalidate (fast 304 when unchanged,
    fresh 200 the moment a file actually changes)."""

    async def get_response(self, path, scope):
        resp = await super().get_response(path, scope)
        resp.headers["Cache-Control"] = "no-cache, must-revalidate"
        return resp


if FRONTEND_DIR.exists():
    app.mount("/static", _NoCacheStaticFiles(directory=str(FRONTEND_DIR)), name="static")


@app.get("/")
def index():
    idx = FRONTEND_DIR / "index.html"
    if not idx.exists():
        return JSONResponse(
            {"error": "frontend not built", "hint": "frontend/index.html missing"},
            status_code=503,
        )
    return FileResponse(idx, headers={"Cache-Control": "no-cache, no-store, must-revalidate"})


@app.get("/radio")
@app.get("/live")
def live_radio():
    page = FRONTEND_DIR / "radio.html"
    if not page.exists():
        page = FRONTEND_DIR / "live-radio.html"
    if not page.exists():
        page = FRONTEND_DIR / "index.html"
    return FileResponse(page, headers={"Cache-Control": "no-cache, no-store, must-revalidate"})


@app.api_route("/stream", methods=["GET", "HEAD"])
def live_stream_redirect():
    return RedirectResponse(url="/api/radio/stream.mp3")


# ----------------------------- YouTube Integration -----------------------------
import uuid
from . import youtube_uploader

YOUTUBE_UPLOAD_JOBS: dict[str, dict] = {}


def _resolve_song_video(song_id: int) -> tuple[Path | None, dict]:
    song = _conn.execute("SELECT * FROM songs WHERE id=?", (song_id,)).fetchone()
    if not song:
        raise HTTPException(404, "Song not found")
    s = dict(song)

    # 1. Existing video on song row
    if s.get("video_path") and Path(s["video_path"]).exists():
        return Path(s["video_path"]), s

    # 2. Rendered exports
    slide_out = EXPORTS_DIR / f"song_{song_id}.mp4"
    if slide_out.exists():
        return slide_out, s
    lyric_out = EXPORTS_DIR / f"song_{song_id}_lyrics.mp4"
    if lyric_out.exists():
        return lyric_out, s

    # 3. Completed video gen
    gen = _conn.execute(
        """SELECT file_path FROM gens
           WHERE song_id=? AND kind='video' AND status='completed' AND file_path IS NOT NULL
           ORDER BY id DESC LIMIT 1""",
        (song_id,),
    ).fetchone()
    if gen and gen["file_path"] and Path(gen["file_path"]).exists():
        return Path(gen["file_path"]), s

    # 4. If only audio exists and ffmpeg is installed, auto-render a slideshow video
    if s.get("mp3_path") and Path(s["mp3_path"]).exists() and have_ffmpeg():
        try:
            export_song(song_id)
            if slide_out.exists():
                return slide_out, s
        except Exception:
            pass

    return None, s


def _build_song_youtube_metadata(s: dict) -> dict:
    account_name = s.get("account") or "myspot"
    title = f"{s.get('title', 'Untitled')} — {account_name}"
    if s.get("bpm"):
        title += f" [{s['bpm']} BPM]"

    desc_lines = [
        f"{s.get('title', 'Untitled')}",
        f"Artist / Channel: {account_name}",
    ]
    if s.get("genre"):
        desc_lines.append(f"Style / Genre: {s['genre']}")
    if s.get("bpm"):
        desc_lines.append(f"Tempo: {s['bpm']} BPM")
    if s.get("suno_id"):
        desc_lines.append(f"\nListen on Suno: https://suno.com/song/{s['suno_id']}")

    lyric_rows = _conn.execute(
        "SELECT text, section FROM lyric_lines WHERE song_id=? ORDER BY idx",
        (s["id"],),
    ).fetchall()
    if lyric_rows:
        desc_lines.append("\n--- Lyrics ---")
        curr_sec = None
        for lr in lyric_rows:
            if lr["section"] and lr["section"] != curr_sec:
                curr_sec = lr["section"]
                desc_lines.append(f"\n[{curr_sec}]")
            desc_lines.append(lr["text"])

    desc_lines.append("\n\nManaged with myspot.")
    desc = "\n".join(desc_lines)

    tags = ["myspot", "suno", "aimusic", account_name]
    if s.get("genre"):
        tags.extend([g.strip() for g in s["genre"].split(",") if g.strip()])

    return {
        "title": title[:100],
        "description": desc[:5000],
        "tags": [t for t in tags if t][:50],
    }


@app.get("/api/youtube/status")
def api_youtube_status():
    return youtube_uploader.get_youtube_status()


@app.get("/api/youtube/auth/url")
def api_youtube_auth_url(port: int = PORT):
    try:
        redirect_uri = f"http://localhost:{port}/api/youtube/auth/callback"
        auth_url, state = youtube_uploader.get_authorization_url(redirect_uri=redirect_uri)
        return {"auth_url": auth_url, "redirect_uri": redirect_uri, "state": state}
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.get("/api/youtube/auth/callback")
def api_youtube_auth_callback(
    code: str = Query(None),
    state: str = Query(None),
    error: str = Query(None),
):
    if error:
        return Response(
            content=f"<!DOCTYPE html><html><body style='font-family:sans-serif;padding:30px;background:#141414;color:#ff6666;'><h3>YouTube Authorization Cancelled or Denied</h3><p>{error}</p><button onclick='window.close()'>Close</button></body></html>",
            media_type="text/html",
            status_code=400,
        )
    if not code:
        return Response(
            content="<!DOCTYPE html><html><body style='font-family:sans-serif;padding:30px;background:#141414;color:#ff6666;'><h3>No Authorization Code Received</h3><button onclick='window.close()'>Close</button></body></html>",
            media_type="text/html",
            status_code=400,
        )
    try:
        redirect_uri = f"http://localhost:{PORT}/api/youtube/auth/callback"
        youtube_uploader.save_credentials_from_code(code, redirect_uri=redirect_uri, state=state)
        return Response(
            content="""<!DOCTYPE html>
<html>
<head><meta charset="utf-8"><title>YouTube Connected</title></head>
<body style="font-family:sans-serif;text-align:center;padding:50px;background:#141414;color:#f0f0f0;">
  <h2>🎉 YouTube Account Connected!</h2>
  <p>Your YouTube channel is successfully linked. You can close this window now.</p>
  <script>
    if (window.opener) { window.opener.postMessage({ type: "youtube_connected" }, "*"); }
    setTimeout(() => window.close(), 1800);
  </script>
</body>
</html>""",
            media_type="text/html",
        )
    except Exception as e:
        return Response(
            content=f"<!DOCTYPE html><html><body style='font-family:sans-serif;padding:30px;background:#141414;color:#ff6666;'><h3>Error connecting YouTube</h3><p>{e}</p><button onclick='window.close()'>Close</button></body></html>",
            media_type="text/html",
            status_code=400,
        )


@app.post("/api/youtube/auth/code")
def api_youtube_auth_code(payload: dict = Body(...)):
    code = payload.get("code")
    state = payload.get("state")
    redirect_uri = payload.get("redirect_uri") or f"http://localhost:{PORT}/api/youtube/auth/callback"
    if not code:
        raise HTTPException(400, "Missing auth code")
    try:
        youtube_uploader.save_credentials_from_code(code, redirect_uri=redirect_uri, state=state)
        return {"status": "ok", "status_info": youtube_uploader.get_youtube_status()}
    except Exception as e:
        raise HTTPException(400, detail=str(e))


@app.post("/api/youtube/open-studio")
def api_youtube_open_studio(payload: dict = Body(...)):
    song_id = payload.get("song_id")
    video_path = payload.get("video_path")
    v_path = None
    s = None
    if song_id:
        v_path, s = _resolve_song_video(int(song_id))
    elif video_path:
        v_path = Path(video_path)

    revealed = False
    if v_path and v_path.exists():
        revealed = youtube_uploader.reveal_in_windows_explorer(v_path)
    opened = youtube_uploader.open_youtube_studio_upload()

    meta = _build_song_youtube_metadata(s) if s else {}
    return {
        "status": "ok",
        "revealed": revealed,
        "opened": opened,
        "video_path": str(v_path) if v_path else None,
        "filename": v_path.name if v_path else None,
        "metadata": meta,
    }


@app.post("/api/youtube/upload")
async def api_youtube_upload(payload: dict = Body(...)):
    song_id = payload.get("song_id")
    if not song_id:
        raise HTTPException(400, "song_id is required")

    status_info = youtube_uploader.get_youtube_status()
    if not status_info.get("authenticated"):
        raise HTTPException(
            401,
            "YouTube is not authenticated. Please connect your channel first or use 1-Click Studio upload.",
        )

    v_path, s = _resolve_song_video(int(song_id))
    if payload.get("video_path"):
        v_path = Path(payload["video_path"])

    if not v_path or not v_path.exists():
        raise HTTPException(
            400,
            "No video file found for this song. Please render a slideshow or lyric video export first, or use Studio upload.",
        )

    meta = _build_song_youtube_metadata(s)
    title = payload.get("title") or meta["title"]
    desc = payload.get("description") or meta["description"]
    tags = payload.get("tags") or meta["tags"]
    privacy = payload.get("privacy", "unlisted")
    made_for_kids = bool(payload.get("made_for_kids", False))

    job_id = f"yt_{uuid.uuid4().hex[:8]}"
    YOUTUBE_UPLOAD_JOBS[job_id] = {
        "id": job_id,
        "song_id": song_id,
        "title": title,
        "video_path": str(v_path),
        "status": "queued",
        "progress": 0.0,
        "stage": "Queued for YouTube upload...",
        "video_id": None,
        "video_url": None,
    }

    async def _upload_worker():
        job = YOUTUBE_UPLOAD_JOBS[job_id]
        job["status"] = "uploading"
        job["stage"] = "Connecting to YouTube API..."
        job["progress"] = 0.05

        def _cb(pct, stage_text):
            job["progress"] = round(pct, 3)
            job["stage"] = stage_text

        try:
            res = await asyncio.to_thread(
                youtube_uploader.upload_video_to_youtube,
                video_path=v_path,
                title=title,
                description=desc,
                tags=tags,
                privacy_status=privacy,
                made_for_kids=made_for_kids,
                progress_callback=_cb,
            )
            job["status"] = "completed"
            job["progress"] = 1.0
            job["stage"] = "Upload complete!"
            job["video_id"] = res["video_id"]
            job["video_url"] = res["url"]

            with _db_lock:
                _conn.execute(
                    "UPDATE songs SET youtube_url = ?, youtube_id = ? WHERE id = ?",
                    (res["url"], res["video_id"], song_id),
                )
        except Exception as e:
            job["status"] = "error"
            job["error"] = str(e)
            job["stage"] = f"Error: {e}"

    asyncio.create_task(_upload_worker())
    return {"job_id": job_id, "status": "queued"}


@app.get("/api/youtube/jobs/{job_id}")
def api_youtube_job_status(job_id: str):
    if job_id not in YOUTUBE_UPLOAD_JOBS:
        raise HTTPException(404, "Upload job not found")
    return YOUTUBE_UPLOAD_JOBS[job_id]


@app.put("/api/songs/{song_id}/youtube")
def api_update_song_youtube(song_id: int, payload: dict = Body(...)):
    youtube_url = (payload.get("youtube_url") or "").strip()
    youtube_id = (payload.get("youtube_id") or "").strip()

    if youtube_url:
        m = re.search(r"(?:v=|youtu\.be/|shorts/)([a-zA-Z0-9_-]{11})", youtube_url)
        if m:
            youtube_id = m.group(1)
            if not youtube_url.startswith("http"):
                youtube_url = f"https://youtu.be/{youtube_id}"
    elif not youtube_url and not youtube_id:
        youtube_url = None
        youtube_id = None

    with _db_lock:
        _conn.execute(
            "UPDATE songs SET youtube_url = ?, youtube_id = ? WHERE id = ?",
            (youtube_url, youtube_id, song_id),
        )

    return {"ok": True, "song_id": song_id, "youtube_url": youtube_url, "youtube_id": youtube_id}


@app.post("/api/youtube/save-secrets")
def api_youtube_save_secrets(payload: dict = Body(...)):
    raw = payload.get("secrets_json")
    if not raw:
        raise HTTPException(400, "Missing secrets_json")
    try:
        p = youtube_uploader.save_client_secrets_json(raw)
        return {"status": "ok", "saved_to": str(p), "status_info": youtube_uploader.get_youtube_status()}
    except Exception as e:
        raise HTTPException(400, detail=str(e))



@app.on_event("startup")
def _startup():
    job_queue.start()


@app.on_event("shutdown")
def _shutdown():
    job_queue.stop()


def main():
    import uvicorn
    uvicorn.run("backend.app:app", host=HOST, port=PORT, reload=False)


if __name__ == "__main__":
    main()
