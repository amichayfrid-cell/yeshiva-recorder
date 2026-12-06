import json
import os
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from mutagen.id3 import TXXX
from mutagen.mp3 import MP3

import config
import reset_data
from core import file_manager
from tests.conftest import make_valid_mp3_bytes
from web import db, storage


def test_decode_raw_label_hex_octal_and_latin1():
    # CP862 bytes for "מקלט" are \x8e\x97\x8c\x88
    assert storage.decode_raw_label(r"\x8e\x97\x8c\x88 4") == "מקלט 4"
    # Octal multi-byte and single-byte escapes: 0x8e=216, 0x97=227, 0x8c=214, 0x88=210 -> CP862 'מקלט'
    assert storage.decode_raw_label(r"\216\227\214\210 4") == "מקלט 4"
    assert storage.decode_raw_label(r"\216 4") == "מ 4"
    # Latin1-misread CP1255 bytes for "מקלט"
    latin1_misread = "מקלט 2".encode("cp1255").decode("latin1")
    assert storage.decode_raw_label(latin1_misread) == "מקלט 2"
    assert storage.decode_raw_label(None) == ""


def test_normalize_recorder_label_variants_and_aliases():
    assert storage.normalize_recorder_label(r"\x8e\x97\x8c\x88 4") == "מקלט 4"
    assert storage.normalize_recorder_label("RECORDER_4") == "מקלט 4"
    assert storage.normalize_recorder_label("REC-4") == "מקלט 4"
    assert storage.normalize_recorder_label("MIKLET 4") == "מקלט 4"
    assert storage.normalize_recorder_label("04") == "מקלט 4"
    assert storage.normalize_recorder_label("בית מדרש") == "מקלט בית מדרש"
    assert storage.normalize_recorder_label("מקלט בית מדרש") == "מקלט בית מדרש"
    assert storage.normalize_recorder_label("מקלט ראשי") == "מקלט ראשי"
    assert storage.normalize_recorder_label("recorder") is None

    # Generic / drive-letter artifacts should return None
    assert storage.normalize_recorder_label("SANDISK") is None
    assert storage.normalize_recorder_label("NO NAME") is None
    assert storage.normalize_recorder_label("D") is None
    assert storage.normalize_recorder_label("מקלט O") is None

    # Saved aliases override normalization
    storage.save_recorder_alias("old_dev", "בית מדרש עליון")
    assert storage.normalize_recorder_label("old_dev") == "בית מדרש עליון"
    assert storage.get_recorder_aliases()["old_dev"] == "בית מדרש עליון"


def test_recorder_sources_crud_and_fallbacks():
    storage.set_recorder_source("folder/lesson.mp3", "RECORDER_3")
    assert storage.get_recorder_source("lesson.mp3") == "מקלט 3"
    # Collision suffix fallback (_1.mp3)
    assert storage.get_recorder_source("lesson_1.mp3") == "מקלט 3"

    # ID3 TXXX:recorder fallback when not in JSON
    id3_mp3 = config.LOCAL_STAGING_DIR / "from_id3.mp3"
    id3_mp3.write_bytes(make_valid_mp3_bytes())
    raw = MP3(str(id3_mp3))
    raw.add_tags()
    raw.tags.add(TXXX(encoding=3, desc="recorder", text=["MIKLET 6"]))
    raw.save()
    assert storage.get_recorder_source("from_id3.mp3", filepath=id3_mp3) == "מקלט 6"

    # Pending audio file in sorting dir gets mapped by set_all_recorders_source
    pending_mp3 = config.LOCAL_STAGING_DIR / "pending_a.mp3"
    pending_mp3.write_bytes(make_valid_mp3_bytes())
    storage.set_recorder_source("other.mp3", "מקלט 3")
    storage.set_all_recorders_source("מקלט 3", "בית מדרש")
    assert storage.get_recorder_source("lesson.mp3") == "מקלט בית מדרש"
    assert storage.get_recorder_source("other.mp3") == "מקלט בית מדרש"
    assert storage.get_recorder_source("pending_a.mp3") == "מקלט בית מדרש"

    storage.remove_recorder_source("lesson.mp3")
    assert storage.get_recorder_source("lesson.mp3") is None


def test_notes_crud_and_30_day_pruning():
    n1 = storage.save_note(
        filename="path/to/lesson_a.mp3",
        original_path="Z:\\lessons\\lesson_a.mp3",
        note_type="הערה",
        description="חסר סוף השיעור",
        student_name="יוסי",
    )
    assert n1["filename"] == "lesson_a.mp3"
    assert n1["status"] == "open"
    assert len(storage.get_notes_for_file("lesson_a.mp3")) == 1

    # Update via int ID and string ID
    assert storage.update_note_status(n1["id"], "resolved") is True
    assert storage.get_notes_for_file("lesson_a.mp3") == []
    assert storage.update_note_status(str(n1["id"]), "open") is True
    assert len(storage.get_notes_for_file("lesson_a.mp3")) == 1

    # Old note (>= 30 days) auto-pruned on load from SQLite
    db.clear_notes()
    old_dt = (datetime.now() - timedelta(days=35)).strftime("%Y-%m-%d %H:%M:%S")
    recent_dt = (datetime.now() - timedelta(days=2)).strftime("%Y-%m-%d %H:%M:%S")
    db.insert_note({"id": 1001, "filename": "old.mp3", "created_at": old_dt, "status": "open"})
    db.insert_note({"id": 1002, "filename": "recent.mp3", "created_at": recent_dt, "status": "open"})
    storage.invalidate_notes_cache()

    loaded = storage.get_notes_data()
    assert [n["id"] for n in loaded] == [1002]
    assert loaded[0]["hebrew_date"]
    assert loaded[0]["created_time"] == recent_dt.split()[1][:5]


def test_ignored_folders_and_directory_browsing_and_search():
    assert storage.is_ignored_folder_name(".git") is True
    assert storage.is_ignored_folder_name("שיעורים למיון") is True
    assert storage.is_ignored_folder_name("ארכיון שיעורים") is True
    assert storage.is_ignored_folder_name("על הגברת החירות") is True
    assert storage.is_ignored_folder_name("אחראי שמע") is True
    assert storage.is_ignored_folder_name("הרב צבי") is False
    assert storage.is_ignored_folder_path("אלול/ארכיון/הרב") is True
    assert storage.is_ignored_folder_path("אלול/רבני הישיבה") is False

    # Build folder tree under NETWORK_MOUNT_POINT
    root = config.NETWORK_MOUNT_POINT
    (root / "שנת התשפז" / "רבני הישיבה" / "הרב אורי" / "עיון בבא מציעא").mkdir(parents=True)
    (root / "שנת התשפז" / "ארכיון ישן").mkdir(parents=True)
    (root / "שיעורים למיון").mkdir(parents=True)
    (root / "שנת התשפז" / "sample.mp3").write_bytes(make_valid_mp3_bytes())

    listing = storage.list_direct_subfolders()
    assert listing["is_root"] is True
    assert [f["name"] for f in listing["subfolders"]] == ["שנת התשפז"]

    sub_listing = storage.list_direct_subfolders("שנת התשפז")
    assert sub_listing["is_root"] is False
    assert [f["name"] for f in sub_listing["subfolders"]] == ["רבני הישיבה"]
    assert sub_listing["audio_files"] == ["sample.mp3"]

    flat = storage.get_all_folders_flat()
    flat_names = {f["name"] for f in flat}
    assert "הרב אורי" in flat_names
    assert "עיון בבא מציעא" in flat_names
    assert "ארכיון ישן" not in flat_names
    assert "שיעורים למיון" not in flat_names

    # Multi-word search across breadcrumb path
    res = storage.search_folders("הרב אורי")
    assert any(r["name"] == "הרב אורי" for r in res)
    res_deep = storage.search_folders("אורי בבא מציעא")
    assert len(res_deep) == 1
    assert res_deep[0]["name"] == "עיון בבא מציעא"

    # Create new folder & validation
    created = storage.create_new_folder(str(root / "שנת התשפז"), "שיעור כללי")
    assert Path(created).is_dir()
    with pytest.raises(ValueError):
        storage.create_new_folder(str(root), "   ")


def test_sqlite_wal_persistence_and_cross_connection_visibility():
    conn = db.get_connection()
    mode = conn.execute("PRAGMA journal_mode;").fetchone()[0]
    assert str(mode).lower() == "wal"

    note = storage.save_note("wal_lesson.mp3", "Z:\\wal_lesson.mp3", "הערה", "בדיקת WAL", "משה")
    storage.set_recorder_source("wal_lesson.mp3", "RECORDER_5")
    storage.save_recorder_alias("dev_wal", "מקלט 5")

    audio_file = config.LOCAL_STAGING_DIR / "wal_lesson.mp3"
    audio_file.write_bytes(make_valid_mp3_bytes())
    file_manager.record_history("orig_wal.mp3", audio_file, "sorted", {"rabbi": "הרב א"})

    # Independent SQLite connection simulates a second process (e.g. recorder.service vs web.service)
    ext_conn = sqlite3.connect(str(db.DB_FILE), timeout=5.0)
    try:
        assert ext_conn.execute("SELECT filename FROM notes WHERE id = ?", (note["id"],)).fetchone()[0] == "wal_lesson.mp3"
        assert ext_conn.execute(
            "SELECT source_label FROM recorder_sources WHERE filename = ?", ("wal_lesson.mp3",)
        ).fetchone()[0] == "מקלט 5"
        assert ext_conn.execute(
            "SELECT normalized_label FROM recorder_aliases WHERE raw_label = ?", ("dev_wal",)
        ).fetchone()[0] == "מקלט 5"
        assert ext_conn.execute(
            "SELECT original_filename FROM history ORDER BY id DESC LIMIT 1"
        ).fetchone()[0] == "orig_wal.mp3"
    finally:
        ext_conn.close()


def test_legacy_json_auto_migration_all_tables_and_idempotency():
    recent_dt = (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d %H:%M:%S")
    storage.NOTES_FILE.write_text(
        json.dumps(
            [
                {
                    "id": 5001,
                    "filename": "migrated.mp3",
                    "original_path": "Z:\\migrated.mp3",
                    "note_type": "הערה",
                    "description": "יובא מ-JSON",
                    "student_name": "אברהם",
                    "created_at": recent_dt,
                    "status": "open",
                }
            ],
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    storage.RECORDER_SOURCES_FILE.write_text(
        json.dumps({"migrated.mp3": "מקלט 4"}, ensure_ascii=False),
        encoding="utf-8",
    )
    storage.RECORDER_ALIASES_FILE.write_text(
        json.dumps({"legacy_rec": "מקלט 7"}, ensure_ascii=False),
        encoding="utf-8",
    )
    config.HISTORY_FILE.write_text(
        json.dumps(
            [
                {
                    "timestamp": "2026-11-14T10:00:00",
                    "original_filename": "REC_0099.mp3",
                    "final_filepath": str(config.LOCAL_STAGING_DIR / "migrated.mp3"),
                    "status": "in_local_staging",
                    "metadata": {"recorder": "מקלט 4"},
                    "sha256": "abc123",
                }
            ],
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    counts1 = db.migrate_legacy_json_if_needed()
    assert counts1 == {
        "notes": 1,
        "recorder_sources": 1,
        "recorder_aliases": 1,
        "history": 1,
    }

    # Legacy JSON files must NOT be deleted
    assert storage.NOTES_FILE.exists()
    assert storage.RECORDER_SOURCES_FILE.exists()
    assert storage.RECORDER_ALIASES_FILE.exists()
    assert config.HISTORY_FILE.exists()

    # Data is queryable through storage & reset_data
    assert [n["id"] for n in storage.get_notes_data()] == [5001]
    assert storage.get_recorder_source("migrated.mp3") == "מקלט 4"
    assert storage.get_recorder_aliases()["legacy_rec"] == "מקלט 7"
    assert reset_data.get_original_name_map().get("migrated.mp3") == "REC_0099.mp3"

    # Second migration call is completely idempotent (0 new rows imported)
    counts2 = db.migrate_legacy_json_if_needed()
    assert counts2 == {
        "notes": 0,
        "recorder_sources": 0,
        "recorder_aliases": 0,
        "history": 0,
    }

    # reset_files(clear_history=True) clears SQLite history too
    reset_data.reset_files(restore_original_names=False, clear_history=True)
    assert db.get_history() == []


def test_migrate_recorder_folder_on_disk_no_delete_on_error_and_no_overwrite(monkeypatch):
    old_dir = config.LOCAL_STAGING_DIR / "RECORDER_9"
    new_dir = config.LOCAL_STAGING_DIR / "מקלט 9"
    old_dir.mkdir(parents=True)
    new_dir.mkdir(parents=True)

    existing_content = b"EXISTING_RECORDING_DO_NOT_OVERWRITE"
    moving_content = b"NEW_RECORDING_TO_PRESERVE_UNIQUELY"
    stuck_content = b"STUCK_RECORDING_MUST_NOT_BE_DELETED"

    (new_dir / "lesson.mp3").write_bytes(existing_content)
    (old_dir / "lesson.mp3").write_bytes(moving_content)
    (old_dir / "stuck.mp3").write_bytes(stuck_content)

    real_replace = os.replace

    def flaky_replace(src, dst):
        if Path(src).name == "stuck.mp3":
            raise OSError("Simulated transient SMB move failure")
        return real_replace(src, dst)

    monkeypatch.setattr(os, "replace", flaky_replace)

    storage.migrate_recorder_folder_on_disk("RECORDER_9", "מקלט 9")

    # Existing destination file must NEVER be overwritten; incoming gets unique suffix
    assert (new_dir / "lesson.mp3").read_bytes() == existing_content
    assert (new_dir / "lesson_1.mp3").read_bytes() == moving_content
    # Failed-to-move file and its directory must NEVER be deleted
    assert (old_dir / "stuck.mp3").exists()
    assert (old_dir / "stuck.mp3").read_bytes() == stuck_content
    assert old_dir.exists()

    # Once move error resolves, remaining file moves cleanly and empty old_dir is removed
    monkeypatch.setattr(os, "replace", real_replace)
    storage.migrate_recorder_folder_on_disk("RECORDER_9", "מקלט 9")
    assert (new_dir / "stuck.mp3").read_bytes() == stuck_content
    assert not old_dir.exists()


def test_folder_explorer_and_creation_reject_path_traversal(tmp_path: Path):
    root = config.NETWORK_MOUNT_POINT
    (root / "שנת התשפז").mkdir(parents=True)

    outside = tmp_path / "outside_secret"
    (outside / "private_dir").mkdir(parents=True)

    # list_direct_subfolders clamps traversal / arbitrary absolute paths back to explorer root
    res_abs = storage.list_direct_subfolders(str(outside))
    assert res_abs["is_root"] is True
    assert all(f["name"] != "private_dir" for f in res_abs["subfolders"])

    res_rel = storage.list_direct_subfolders("../../outside_secret")
    assert res_rel["is_root"] is True
    assert all(f["name"] != "private_dir" for f in res_rel["subfolders"])

    # create_new_folder rejects outside base_folder and traversal/separator folder names
    with pytest.raises(ValueError):
        storage.create_new_folder(str(outside), "new_sub")
    for bad_name in (".", "..", "../escape", "sub/nested", "sub\\nested", "bad\x00name"):
        with pytest.raises(ValueError):
            storage.create_new_folder(str(root), bad_name)
