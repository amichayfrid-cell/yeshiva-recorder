import json
import sqlite3
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

import config

_INITIAL_DATA_DIR: Path = config.DATA_DIR
_INITIAL_DB_FILE: Path = config.DATA_DIR / "yeshiva.db"

# Module-level overrideable DB path (can be monkeypatched in tests)
DB_FILE: Path = _INITIAL_DB_FILE

_DB_LOCK = threading.RLock()
_CONN: Optional[sqlite3.Connection] = None
_CONN_PATH: Optional[Path] = None


def get_db_path() -> Path:
    """
    Resolves the active SQLite database path.
    Supports overriding either db.DB_FILE directly or config.DATA_DIR in tests.
    """
    if DB_FILE != _INITIAL_DB_FILE:
        return Path(DB_FILE)
    if config.DATA_DIR != _INITIAL_DATA_DIR:
        return Path(config.DATA_DIR) / "yeshiva.db"
    return Path(DB_FILE)


def reset_db_connection() -> None:
    """Closes and clears the cached SQLite connection (used for test isolation)."""
    global _CONN, _CONN_PATH
    with _DB_LOCK:
        if _CONN is not None:
            try:
                _CONN.close()
            except Exception:
                pass
        _CONN = None
        _CONN_PATH = None


def _ensure_schema(conn: sqlite3.Connection) -> None:
    with conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS kv_meta (
                key TEXT PRIMARY KEY,
                value TEXT
            );

            CREATE TABLE IF NOT EXISTS notes (
                id INTEGER PRIMARY KEY,
                filename TEXT NOT NULL,
                original_path TEXT DEFAULT '',
                note_type TEXT DEFAULT 'הערה',
                description TEXT DEFAULT '',
                student_name TEXT DEFAULT 'תלמיד אנונימי',
                created_at TEXT DEFAULT '',
                created_time TEXT DEFAULT '',
                hebrew_date TEXT DEFAULT '',
                status TEXT DEFAULT 'open'
            );

            CREATE INDEX IF NOT EXISTS idx_notes_filename_status
                ON notes (filename, status);

            CREATE TABLE IF NOT EXISTS recorder_sources (
                filename TEXT PRIMARY KEY,
                source_label TEXT NOT NULL,
                updated_at REAL NOT NULL
            );

            CREATE TABLE IF NOT EXISTS recorder_aliases (
                raw_label TEXT PRIMARY KEY,
                normalized_label TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp TEXT NOT NULL,
                original_filename TEXT NOT NULL,
                final_filepath TEXT NOT NULL,
                status TEXT NOT NULL,
                metadata_json TEXT NOT NULL,
                sha256 TEXT
            );
            """
        )


def get_connection() -> sqlite3.Connection:
    """Returns an initialized WAL-mode SQLite connection for the active DB path."""
    global _CONN, _CONN_PATH
    with _DB_LOCK:
        target_path = get_db_path().resolve()
        if _CONN is not None and _CONN_PATH == target_path and target_path.exists():
            return _CONN

        if _CONN is not None:
            reset_db_connection()

        target_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(target_path), timeout=5.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA busy_timeout=5000;")
        _ensure_schema(conn)
        _CONN = conn
        _CONN_PATH = target_path
        return conn


def init_db(migrate: bool = True) -> Path:
    """Initializes schema (and optionally runs one-time legacy JSON migration)."""
    with _DB_LOCK:
        get_connection()
        if migrate:
            migrate_legacy_json_if_needed()
        return get_db_path()


# ==========================================
# Key-Value Metadata Helpers
# ==========================================

def get_meta(key: str, default: Optional[str] = None) -> Optional[str]:
    with _DB_LOCK:
        conn = get_connection()
        row = conn.execute("SELECT value FROM kv_meta WHERE key = ?", (key,)).fetchone()
        return row["value"] if row is not None else default


def set_meta(key: str, value: str) -> None:
    with _DB_LOCK:
        conn = get_connection()
        with conn:
            conn.execute(
                "INSERT INTO kv_meta (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, str(value)),
            )


def _mark_meta_if_unset(conn: sqlite3.Connection, key: str, value: str = "1") -> None:
    conn.execute(
        "INSERT OR IGNORE INTO kv_meta (key, value) VALUES (?, ?)",
        (key, value),
    )


# ==========================================
# One-Time Idempotent Legacy JSON Migration
# ==========================================

def _resolve_legacy_paths(
    notes_file: Optional[Path] = None,
    sources_file: Optional[Path] = None,
    aliases_file: Optional[Path] = None,
    history_file: Optional[Path] = None,
) -> Dict[str, Path]:
    storage_mod = sys.modules.get("web.storage")
    data_dir = Path(config.DATA_DIR)
    return {
        "notes": Path(notes_file) if notes_file is not None else Path(
            getattr(storage_mod, "NOTES_FILE", data_dir / "notes.json")
        ),
        "sources": Path(sources_file) if sources_file is not None else Path(
            getattr(storage_mod, "RECORDER_SOURCES_FILE", data_dir / "recorder_sources.json")
        ),
        "aliases": Path(aliases_file) if aliases_file is not None else Path(
            getattr(storage_mod, "RECORDER_ALIASES_FILE", data_dir / "recorder_aliases.json")
        ),
        "history": Path(history_file) if history_file is not None else Path(config.HISTORY_FILE),
    }


def migrate_legacy_json_if_needed(
    notes_file: Optional[Path] = None,
    sources_file: Optional[Path] = None,
    aliases_file: Optional[Path] = None,
    history_file: Optional[Path] = None,
) -> Dict[str, int]:
    """
    One-time idempotent migration from legacy JSON files into SQLite tables.
    Imports each legacy JSON file only if its corresponding table is empty and
    the migration flag in kv_meta is not yet set. Legacy JSON files are NEVER deleted.
    Returns a dict with imported counts per table.
    """
    imported = {
        "notes": 0,
        "recorder_sources": 0,
        "recorder_aliases": 0,
        "history": 0,
    }
    paths = _resolve_legacy_paths(notes_file, sources_file, aliases_file, history_file)

    with _DB_LOCK:
        conn = get_connection()

        # 1. Notes
        if _get_meta_in_conn(conn, "migrated_notes_json") != "1":
            count = conn.execute("SELECT COUNT(*) FROM notes").fetchone()[0]
            if count > 0:
                with conn:
                    _mark_meta_if_unset(conn, "migrated_notes_json", "1")
            elif paths["notes"].exists():
                try:
                    raw_notes = json.loads(paths["notes"].read_text(encoding="utf-8"))
                except (json.JSONDecodeError, OSError):
                    raw_notes = None
                if isinstance(raw_notes, list):
                    with conn:
                        next_fallback_id = int(time.time() * 1000)
                        for item in raw_notes:
                            if not isinstance(item, dict):
                                continue
                            raw_id = item.get("id")
                            try:
                                note_id = int(str(raw_id).strip())
                            except (TypeError, ValueError):
                                note_id = next_fallback_id
                                next_fallback_id += 1
                            cur = conn.execute(
                                """
                                INSERT OR IGNORE INTO notes
                                (id, filename, original_path, note_type, description,
                                 student_name, created_at, created_time, hebrew_date, status)
                                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                                """,
                                (
                                    note_id,
                                    str(item.get("filename") or ""),
                                    str(item.get("original_path") or ""),
                                    str(item.get("note_type") or "הערה"),
                                    str(item.get("description") or ""),
                                    str(item.get("student_name") or "תלמיד אנונימי"),
                                    str(item.get("created_at") or ""),
                                    str(item.get("created_time") or ""),
                                    str(item.get("hebrew_date") or ""),
                                    str(item.get("status") or "open"),
                                ),
                            )
                            if cur.rowcount > 0:
                                imported["notes"] += 1
                        _mark_meta_if_unset(conn, "migrated_notes_json", "1")

        # 2. Recorder sources
        if _get_meta_in_conn(conn, "migrated_recorder_sources_json") != "1":
            count = conn.execute("SELECT COUNT(*) FROM recorder_sources").fetchone()[0]
            if count > 0:
                with conn:
                    _mark_meta_if_unset(conn, "migrated_recorder_sources_json", "1")
            elif paths["sources"].exists():
                try:
                    raw_sources = json.loads(paths["sources"].read_text(encoding="utf-8"))
                except (json.JSONDecodeError, OSError):
                    raw_sources = None
                if isinstance(raw_sources, dict):
                    now_ts = time.time()
                    with conn:
                        for fn, lbl in raw_sources.items():
                            if not fn or lbl is None:
                                continue
                            cur = conn.execute(
                                """
                                INSERT OR IGNORE INTO recorder_sources (filename, source_label, updated_at)
                                VALUES (?, ?, ?)
                                """,
                                (str(fn), str(lbl), now_ts),
                            )
                            if cur.rowcount > 0:
                                imported["recorder_sources"] += 1
                        _mark_meta_if_unset(conn, "migrated_recorder_sources_json", "1")

        # 3. Recorder aliases
        if _get_meta_in_conn(conn, "migrated_recorder_aliases_json") != "1":
            count = conn.execute("SELECT COUNT(*) FROM recorder_aliases").fetchone()[0]
            if count > 0:
                with conn:
                    _mark_meta_if_unset(conn, "migrated_recorder_aliases_json", "1")
            elif paths["aliases"].exists():
                try:
                    raw_aliases = json.loads(paths["aliases"].read_text(encoding="utf-8"))
                except (json.JSONDecodeError, OSError):
                    raw_aliases = None
                if isinstance(raw_aliases, dict):
                    with conn:
                        for raw_k, norm_v in raw_aliases.items():
                            if not raw_k or norm_v is None:
                                continue
                            cur = conn.execute(
                                """
                                INSERT OR IGNORE INTO recorder_aliases (raw_label, normalized_label)
                                VALUES (?, ?)
                                """,
                                (str(raw_k), str(norm_v)),
                            )
                            if cur.rowcount > 0:
                                imported["recorder_aliases"] += 1
                        _mark_meta_if_unset(conn, "migrated_recorder_aliases_json", "1")

        # 4. History
        if _get_meta_in_conn(conn, "migrated_history_json") != "1":
            count = conn.execute("SELECT COUNT(*) FROM history").fetchone()[0]
            if count > 0:
                with conn:
                    _mark_meta_if_unset(conn, "migrated_history_json", "1")
            elif paths["history"].exists():
                try:
                    raw_history = json.loads(paths["history"].read_text(encoding="utf-8"))
                except (json.JSONDecodeError, OSError):
                    raw_history = None
                if isinstance(raw_history, list):
                    max_entries = getattr(config, "MAX_HISTORY_ENTRIES", 500)
                    entries = raw_history[-max_entries:] if max_entries and len(raw_history) > max_entries else raw_history
                    with conn:
                        for item in entries:
                            if not isinstance(item, dict):
                                continue
                            meta_obj = item.get("metadata")
                            if not isinstance(meta_obj, dict):
                                meta_obj = {}
                            conn.execute(
                                """
                                INSERT INTO history
                                (timestamp, original_filename, final_filepath, status, metadata_json, sha256)
                                VALUES (?, ?, ?, ?, ?, ?)
                                """,
                                (
                                    str(item.get("timestamp") or ""),
                                    str(item.get("original_filename") or ""),
                                    str(item.get("final_filepath") or ""),
                                    str(item.get("status") or ""),
                                    json.dumps(meta_obj, ensure_ascii=False),
                                    item.get("sha256"),
                                ),
                            )
                            imported["history"] += 1
                        _mark_meta_if_unset(conn, "migrated_history_json", "1")

    return imported


def _get_meta_in_conn(conn: sqlite3.Connection, key: str) -> Optional[str]:
    row = conn.execute("SELECT value FROM kv_meta WHERE key = ?", (key,)).fetchone()
    return row["value"] if row is not None else None


# ==========================================
# Notes CRUD
# ==========================================

def _row_to_note_dict(row: sqlite3.Row) -> Dict[str, Any]:
    return {
        "id": row["id"],
        "filename": row["filename"],
        "original_path": row["original_path"],
        "note_type": row["note_type"],
        "description": row["description"],
        "student_name": row["student_name"],
        "created_at": row["created_at"],
        "created_time": row["created_time"],
        "hebrew_date": row["hebrew_date"],
        "status": row["status"],
    }


def get_all_notes() -> List[Dict[str, Any]]:
    with _DB_LOCK:
        conn = get_connection()
        rows = conn.execute(
            """
            SELECT id, filename, original_path, note_type, description,
                   student_name, created_at, created_time, hebrew_date, status
            FROM notes
            ORDER BY created_at DESC, id DESC
            """
        ).fetchall()
        return [_row_to_note_dict(r) for r in rows]


def insert_note(note: Dict[str, Any]) -> Dict[str, Any]:
    with _DB_LOCK:
        conn = get_connection()
        with conn:
            row = conn.execute("SELECT MAX(id) FROM notes").fetchone()
            max_id = row[0] if row is not None and row[0] is not None else 0

            raw_id = note.get("id")
            if raw_id is None:
                note_id = max(int(time.time() * 1000), max_id + 1)
            else:
                try:
                    note_id = int(str(raw_id).strip())
                except (TypeError, ValueError):
                    note_id = max(int(time.time() * 1000), max_id + 1)
                if conn.execute("SELECT 1 FROM notes WHERE id = ?", (note_id,)).fetchone() is not None:
                    note_id = max(note_id + 1, max_id + 1)

            stored = {
                "id": note_id,
                "filename": str(note.get("filename") or ""),
                "original_path": str(note.get("original_path") or ""),
                "note_type": str(note.get("note_type") or "הערה"),
                "description": str(note.get("description") or ""),
                "student_name": str(note.get("student_name") or "תלמיד אנונימי"),
                "created_at": str(note.get("created_at") or ""),
                "created_time": str(note.get("created_time") or ""),
                "hebrew_date": str(note.get("hebrew_date") or ""),
                "status": str(note.get("status") or "open"),
            }
            conn.execute(
                """
                INSERT INTO notes
                (id, filename, original_path, note_type, description,
                 student_name, created_at, created_time, hebrew_date, status)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    stored["id"],
                    stored["filename"],
                    stored["original_path"],
                    stored["note_type"],
                    stored["description"],
                    stored["student_name"],
                    stored["created_at"],
                    stored["created_time"],
                    stored["hebrew_date"],
                    stored["status"],
                ),
            )
            _mark_meta_if_unset(conn, "migrated_notes_json", "1")
        return stored


def update_note_status(note_id: Any, status: str) -> bool:
    if note_id is None:
        return False
    str_id = str(note_id).strip()
    if not str_id:
        return False
    try:
        int_id = int(str_id)
    except ValueError:
        return False

    with _DB_LOCK:
        conn = get_connection()
        with conn:
            cur = conn.execute(
                "UPDATE notes SET status = ? WHERE id = ?",
                (str(status), int_id),
            )
            return cur.rowcount > 0


def update_note_fields(
    note_id: int,
    hebrew_date: Optional[str] = None,
    created_time: Optional[str] = None,
) -> bool:
    updates = []
    params: List[Any] = []
    if hebrew_date is not None:
        updates.append("hebrew_date = ?")
        params.append(hebrew_date)
    if created_time is not None:
        updates.append("created_time = ?")
        params.append(created_time)
    if not updates:
        return False
    params.append(int(note_id))

    with _DB_LOCK:
        conn = get_connection()
        with conn:
            cur = conn.execute(
                f"UPDATE notes SET {', '.join(updates)} WHERE id = ?",
                params,
            )
            return cur.rowcount > 0


def delete_notes_by_ids(note_ids: List[int]) -> int:
    if not note_ids:
        return 0
    placeholders = ",".join("?" for _ in note_ids)
    with _DB_LOCK:
        conn = get_connection()
        with conn:
            cur = conn.execute(
                f"DELETE FROM notes WHERE id IN ({placeholders})",
                [int(nid) for nid in note_ids],
            )
            return cur.rowcount


def clear_notes() -> int:
    with _DB_LOCK:
        conn = get_connection()
        with conn:
            cur = conn.execute("DELETE FROM notes")
            return cur.rowcount


# ==========================================
# Recorder Sources CRUD
# ==========================================

def get_all_recorder_sources() -> Dict[str, str]:
    with _DB_LOCK:
        conn = get_connection()
        rows = conn.execute(
            "SELECT filename, source_label FROM recorder_sources"
        ).fetchall()
        return {row["filename"]: row["source_label"] for row in rows}


def get_recorder_source_entry(filename: str) -> Optional[str]:
    with _DB_LOCK:
        conn = get_connection()
        row = conn.execute(
            "SELECT source_label FROM recorder_sources WHERE filename = ?",
            (filename,),
        ).fetchone()
        return row["source_label"] if row is not None else None


def upsert_recorder_source(filename: str, source_label: str) -> None:
    now_ts = time.time()
    with _DB_LOCK:
        conn = get_connection()
        with conn:
            conn.execute(
                """
                INSERT INTO recorder_sources (filename, source_label, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(filename) DO UPDATE SET
                    source_label = excluded.source_label,
                    updated_at = excluded.updated_at
                """,
                (filename, source_label, now_ts),
            )
            _mark_meta_if_unset(conn, "migrated_recorder_sources_json", "1")


def bulk_upsert_recorder_sources(mapping: Dict[str, str]) -> None:
    if not mapping:
        return
    now_ts = time.time()
    rows = [(str(fn), str(lbl), now_ts) for fn, lbl in mapping.items() if fn and lbl is not None]
    if not rows:
        return
    with _DB_LOCK:
        conn = get_connection()
        with conn:
            conn.executemany(
                """
                INSERT INTO recorder_sources (filename, source_label, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(filename) DO UPDATE SET
                    source_label = excluded.source_label,
                    updated_at = excluded.updated_at
                """,
                rows,
            )
            _mark_meta_if_unset(conn, "migrated_recorder_sources_json", "1")


def delete_recorder_source(filename: str) -> bool:
    with _DB_LOCK:
        conn = get_connection()
        with conn:
            cur = conn.execute(
                "DELETE FROM recorder_sources WHERE filename = ?",
                (filename,),
            )
            return cur.rowcount > 0


# ==========================================
# Recorder Aliases CRUD
# ==========================================

def get_all_recorder_aliases() -> Dict[str, str]:
    with _DB_LOCK:
        conn = get_connection()
        rows = conn.execute(
            "SELECT raw_label, normalized_label FROM recorder_aliases"
        ).fetchall()
        return {row["raw_label"]: row["normalized_label"] for row in rows}


def upsert_recorder_alias(raw_label: str, normalized_label: str) -> None:
    with _DB_LOCK:
        conn = get_connection()
        with conn:
            conn.execute(
                """
                INSERT INTO recorder_aliases (raw_label, normalized_label)
                VALUES (?, ?)
                ON CONFLICT(raw_label) DO UPDATE SET
                    normalized_label = excluded.normalized_label
                """,
                (raw_label, normalized_label),
            )
            _mark_meta_if_unset(conn, "migrated_recorder_aliases_json", "1")


def replace_recorder_aliases(aliases: Dict[str, str]) -> None:
    rows = [(str(k), str(v)) for k, v in aliases.items() if k and v is not None]
    with _DB_LOCK:
        conn = get_connection()
        with conn:
            conn.execute("DELETE FROM recorder_aliases")
            if rows:
                conn.executemany(
                    "INSERT INTO recorder_aliases (raw_label, normalized_label) VALUES (?, ?)",
                    rows,
                )
            _mark_meta_if_unset(conn, "migrated_recorder_aliases_json", "1")


# ==========================================
# History CRUD
# ==========================================

def append_history(
    timestamp: str,
    original_filename: str,
    final_filepath: str,
    status: str,
    metadata: Optional[Dict[str, Any]] = None,
    sha256: Optional[str] = None,
    max_entries: Optional[int] = None,
) -> int:
    limit = max_entries if max_entries is not None else getattr(config, "MAX_HISTORY_ENTRIES", 500)
    metadata_json = json.dumps(metadata or {}, ensure_ascii=False)

    with _DB_LOCK:
        conn = get_connection()
        with conn:
            cur = conn.execute(
                """
                INSERT INTO history
                (timestamp, original_filename, final_filepath, status, metadata_json, sha256)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    str(timestamp),
                    str(original_filename),
                    str(final_filepath),
                    str(status),
                    metadata_json,
                    sha256,
                ),
            )
            new_id = cur.lastrowid
            if limit and limit > 0:
                conn.execute(
                    """
                    DELETE FROM history
                    WHERE id NOT IN (
                        SELECT id FROM history ORDER BY id DESC LIMIT ?
                    )
                    """,
                    (int(limit),),
                )
            _mark_meta_if_unset(conn, "migrated_history_json", "1")
            return int(new_id or 0)


def get_history(limit: Optional[int] = None) -> List[Dict[str, Any]]:
    with _DB_LOCK:
        conn = get_connection()
        if limit is not None and limit > 0:
            rows = conn.execute(
                """
                SELECT id, timestamp, original_filename, final_filepath, status, metadata_json, sha256
                FROM (
                    SELECT id, timestamp, original_filename, final_filepath, status, metadata_json, sha256
                    FROM history
                    ORDER BY id DESC
                    LIMIT ?
                )
                ORDER BY id ASC
                """,
                (int(limit),),
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT id, timestamp, original_filename, final_filepath, status, metadata_json, sha256
                FROM history
                ORDER BY id ASC
                """
            ).fetchall()

        results: List[Dict[str, Any]] = []
        for row in rows:
            try:
                meta = json.loads(row["metadata_json"]) if row["metadata_json"] else {}
            except (json.JSONDecodeError, TypeError):
                meta = {}
            results.append(
                {
                    "id": row["id"],
                    "timestamp": row["timestamp"],
                    "original_filename": row["original_filename"],
                    "final_filepath": row["final_filepath"],
                    "status": row["status"],
                    "metadata": meta,
                    "sha256": row["sha256"],
                }
            )
        return results


def clear_history() -> int:
    with _DB_LOCK:
        conn = get_connection()
        with conn:
            cur = conn.execute("DELETE FROM history")
            return cur.rowcount
