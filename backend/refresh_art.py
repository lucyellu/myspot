"""Keep every copy of a song's cover in step with the cover currently set on Suno.

suno-dl's nightly sync (suno_nightly.py) re-downloads a song's cover whenever it
changes on Suno and records the file as `local_art` in suno_meta.db. The same
song often has more than one copy in the library (an old SunoSync folder, a
dated snapshot folder, the nightly folder), and each copy has its own .jpg.
This copies the fresh cover over every copy myspot knows by that Suno ID, so the
player shows the same, current art everywhere. Files are replaced in place, so
no reindex is needed, and sync_oracle.py picks the new files up by their size.

Runs automatically after every reindex and from POST /api/repair-art.
By hand (the server does not need to be running):

    python -m backend.refresh_art
"""

from __future__ import annotations

import os
import shutil
import sqlite3
from pathlib import Path

from . import config

MIN_GOOD = 512  # px on the short side; a blurrier cover never replaces a sharper one

try:
    from PIL import Image as _Image

    def _dim(p: Path) -> int:
        try:
            with _Image.open(p) as im:
                return min(im.size)
        except Exception:
            return 0
except ImportError:  # Pillow missing: trust the source cover
    def _dim(p: Path) -> int:
        return 9999


def _key(p: str | Path) -> str:
    return os.path.normcase(os.path.abspath(str(p)))


def _load_meta_art(meta_db: Path) -> dict[str, Path]:
    """suno_id -> the cover file suno-dl keeps current."""
    conn = sqlite3.connect(f"file:{meta_db.as_posix()}?mode=ro", uri=True)
    try:
        try:
            rows = conn.execute(
                "SELECT id, local_art FROM songs "
                "WHERE local_art IS NOT NULL AND local_art != '' AND COALESCE(art_low_res, 0) = 0"
            ).fetchall()
        except sqlite3.OperationalError:  # older suno_meta.db without art_low_res
            rows = conn.execute(
                "SELECT id, local_art FROM songs WHERE local_art IS NOT NULL AND local_art != ''"
            ).fetchall()
    finally:
        conn.close()
    return {sid: Path(p) for sid, p in rows if sid and p}


def sync_covers(conn: sqlite3.Connection, meta_db: Path | None = None) -> dict:
    """Copy each song's current Suno cover onto every myspot copy of that song.

    `conn` is a myspot database connection; only songs with a suno_id and a
    jpg_path are touched. Returns counts for logging.
    """
    meta_db = Path(meta_db or config.SUNO_META_DB)
    if not meta_db.exists():
        return {"ok": False, "reason": f"suno_meta.db not found at {meta_db}"}

    art = _load_meta_art(meta_db)
    updated = unchanged = skipped = 0
    rows = conn.execute(
        "SELECT suno_id, jpg_path FROM songs WHERE suno_id IS NOT NULL AND jpg_path IS NOT NULL"
    ).fetchall()

    for suno_id, jpg_path in rows:
        src = art.get(suno_id)
        if src is None:
            continue
        dst = Path(jpg_path)
        if _key(src) == _key(dst):
            unchanged += 1
            continue
        if not src.exists():
            skipped += 1
            continue
        if dst.exists() and dst.stat().st_size == src.stat().st_size:
            unchanged += 1
            continue
        if dst.exists():
            src_dim = _dim(src)
            if src_dim < MIN_GOOD and _dim(dst) > src_dim:
                skipped += 1
                continue
        try:
            dst.parent.mkdir(parents=True, exist_ok=True)
            tmp = dst.with_name(dst.name + ".part")
            shutil.copyfile(src, tmp)
            os.replace(tmp, dst)  # atomic swap, so the player never reads a half-written file
            updated += 1
        except OSError:
            skipped += 1

    return {"ok": True, "updated": updated, "unchanged": unchanged, "skipped": skipped}


def main() -> None:
    if not config.DB_PATH.exists():
        print(f"[covers] myspot database not found at {config.DB_PATH}; run a reindex first")
        return
    conn = sqlite3.connect(str(config.DB_PATH))
    try:
        result = sync_covers(conn)
    finally:
        conn.close()
    if not result.get("ok"):
        print(f"[covers] {result.get('reason')}")
        return
    print(f"[covers] {result['updated']} updated, {result['unchanged']} already current, "
          f"{result['skipped']} skipped")


if __name__ == "__main__":
    main()
