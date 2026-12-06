import re
import json
import os
import time
import threading
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Any, Optional

import config
from core.file_manager import get_unique_filepath
from core.hebrew_date import get_hebrew_date_str
from web import db

NOTES_FILE = config.DATA_DIR / "notes.json"

RECORDER_SOURCES_FILE = config.DATA_DIR / "recorder_sources.json"
_RECORDER_SOURCES_CACHE: Optional[Dict[str, str]] = None
_RECORDER_NEGATIVE_CACHE: set = set()

RECORDER_ALIASES_FILE = config.DATA_DIR / "recorder_aliases.json"
_RECORDER_ALIASES_CACHE: Optional[Dict[str, str]] = None
_DEFAULT_FIXES_APPLIED: bool = False

DEFAULT_RECORDER_ALIASES: Dict[str, str] = {
    "מקלט מדברה": "מקלט 2",
    "מדברה": "מקלט 2",
}


def _ensure_legacy_migrated() -> None:
    """Runs idempotent one-time JSON -> SQLite migration using current module file paths."""
    db.migrate_legacy_json_if_needed(
        notes_file=NOTES_FILE,
        sources_file=RECORDER_SOURCES_FILE,
        aliases_file=RECORDER_ALIASES_FILE,
    )


def get_recorder_aliases() -> Dict[str, str]:
    global _RECORDER_ALIASES_CACHE
    _ensure_legacy_migrated()
    aliases = db.get_all_recorder_aliases()

    # Seed defaults if not present & break any reverse loop (e.g. 'מקלט 2' -> 'מקלט מדברה')
    changed = False
    for src_k, dst_v in DEFAULT_RECORDER_ALIASES.items():
        if aliases.get(dst_v) == src_k:
            aliases.pop(dst_v, None)
            changed = True
        num_m = re.fullmatch(r'מקלט\s+(\d+)', dst_v)
        if num_m and aliases.get(num_m.group(1)) == src_k:
            aliases.pop(num_m.group(1), None)
            changed = True
        if src_k not in aliases:
            aliases[src_k] = dst_v
            changed = True

    if changed:
        try:
            db.replace_recorder_aliases(aliases)
        except Exception:
            pass

    _RECORDER_ALIASES_CACHE = dict(aliases)
    return dict(aliases)


def save_recorder_alias(old_label: str, new_label: str):
    global _RECORDER_ALIASES_CACHE
    if not old_label or not new_label:
        return
    aliases = get_recorder_aliases()
    clean_new = clean_user_recorder_label(new_label) if 'clean_user_recorder_label' in globals() else str(new_label).strip()
    clean_old = str(old_label).strip()
    dec_old = decode_raw_label(old_label)

    # Remove clean_new (and its number/normalized forms) as keys so a renamed target never resolves backwards
    keys_to_drop = {clean_new, str(new_label).strip(), decode_raw_label(new_label)}
    m_new_num = re.fullmatch(r'מקלט\s+(\d+)', clean_new)
    if m_new_num:
        keys_to_drop.add(m_new_num.group(1))
    for k_drop in keys_to_drop:
        if k_drop:
            aliases.pop(k_drop, None)

    # Update any chained aliases that previously pointed to old_label
    old_match_set = {x for x in (clean_old, dec_old) if x}
    for k, v in list(aliases.items()):
        if v in old_match_set and k not in keys_to_drop:
            aliases[k] = clean_new

    if clean_old and clean_old != clean_new:
        aliases[clean_old] = clean_new
    if dec_old and dec_old != clean_new:
        aliases[dec_old] = clean_new

    # Only add numeric shorthand alias if old_label wasn't itself a pure different number collision or keep explicit
    num_match = re.search(r'(\d+)', clean_old)
    if num_match:
        num = num_match.group(1)
        if num != clean_new and f"מקלט {num}" != clean_new:
            aliases[num] = clean_new
            aliases[f"מקלט {num}"] = clean_new

    db.replace_recorder_aliases(aliases)
    _RECORDER_ALIASES_CACHE = dict(aliases)


def decode_raw_label(raw_label: Optional[str]) -> str:
    """
    Decodes raw drive labels that might contain hex escapes (e.g. '\\x8e\\x97\\x8c\\x88 4'),
    octal escapes, CP862 (Hebrew DOS OEM) bytes, CP1255, or Latin-1 artifacts.
    """
    if not raw_label:
        return ""
    s = str(raw_label).strip()

    # 1. Handle hex escapes like \x8e\x97\x8c\x88 or \x8e\x97\x8c\x88\ 4
    if r'\x' in s or r'\X' in s:
        try:
            def rep_hex(m):
                hex_str = m.group(0)
                byte_vals = bytes.fromhex(re.sub(r'\\[xX]', '', hex_str))
                for enc in ('cp862', 'cp1255', 'utf-8'):
                    try:
                        return byte_vals.decode(enc)
                    except Exception:
                        pass
                return hex_str
            s = re.sub(r'(?:\\[xX][0-9a-fA-F]{2})+', rep_hex, s)
        except Exception:
            pass

    # 2. Handle octal escapes like \216\227\214\210 (common in blkid / lsblk)
    if re.search(r'\\[0-3][0-7]{2}', s):
        try:
            def rep_oct(m):
                byte_vals = bytes(int(o, 8) for o in re.findall(r'[0-3][0-7]{2}', m.group(0)))
                for enc in ('cp862', 'cp1255', 'utf-8'):
                    try:
                        return byte_vals.decode(enc)
                    except Exception:
                        pass
                return m.group(0)
            s = re.sub(r'(?:\\[0-3][0-7]{2})+', rep_oct, s)
        except Exception:
            pass

    # 3. Handle high-byte characters (ord >= 0x80) misread as Latin-1
    if any(0x80 <= ord(c) <= 0xFF for c in s):
        try:
            raw_bytes = s.encode('latin1')
            for enc in ('cp862', 'cp1255', 'utf-8'):
                try:
                    decoded = raw_bytes.decode(enc)
                    if any('֐' <= c <= '׿' for c in decoded):
                        s = decoded
                        break
                except Exception:
                    pass
        except Exception:
            pass

    # Clean escaped spaces or backslashes like '\ 4' or '4\'
    s = s.replace('\\', ' ')
    s = re.sub(r'\s+', ' ', s).strip()
    return s


def clean_user_recorder_label(raw_label: Optional[str]) -> str:
    """
    Cleans a recorder name explicitly entered by the user.
    - Pure numbers like '4' or '04' -> 'מקלט 4'
    - 'RECORDER 4', 'REC 4' -> 'מקלט 4'
    - Single Hebrew letter like 'א' -> 'מקלט א'
    - Otherwise preserves the user's exact input (e.g. 'בית מדרש', 'מדברה', 'מקלט מדברה').
    """
    if not raw_label:
        return "מקלט 1"
    s = decode_raw_label(str(raw_label).strip())
    # Pure number
    m_num = re.fullmatch(r'0*([1-9][0-9]*)', s)
    if m_num:
        return f"מקלט {m_num.group(1)}"
    # English RECORDER pattern
    m_eng = re.search(r'(?:RECORDER|MIKLET|MEKALET|REC|DOK|USB)[\s_-]*([0-9]+|[a-zA-Z]|א-ת)', s, re.IGNORECASE)
    if m_eng:
        val = m_eng.group(1).strip()
        return f"מקלט {val}"
    # Single Hebrew letter
    if len(s) == 1 and ('֐' <= s <= '׿'):
        return f"מקלט {s}"
    return s


def normalize_recorder_label(raw_label: Optional[str]) -> Optional[str]:
    """
    Cleans and normalizes various recorder naming conventions into a clean Hebrew label.
    Decodes CP862/hex escapes automatically.
    Persists user custom names across sessions.
    Examples:
    - '\\x8e\\x97\\x8c\\x88 4' -> 'מקלט 4'
    - 'מקלט 4', 'מקלט_4', 'מקלט-4', 'מקלט4' -> 'מקלט 4'
    - 'RECORDER 4', 'RECORDER_4', 'REC-4', 'REC4' -> 'מקלט 4'
    - 'MIKLET 4', 'MEKALET 4', 'MIKLET_4' -> 'מקלט 4'
    - 'DOK 4', 'USB 4', 'USB4' -> 'מקלט 4'
    - '4', '04' -> 'מקלט 4'
    - 'מקלט ראשי', 'ספרייה', 'בית מדרש' -> 'מקלט בית מדרש' / keep custom
    """
    if not raw_label:
        return None
    raw_str = str(raw_label).strip()
    clean = decode_raw_label(raw_str)
    if not clean:
        return None

    # Check custom user aliases first
    aliases = get_recorder_aliases()
    if raw_str in aliases:
        return aliases[raw_str]
    if clean in aliases:
        return aliases[clean]
    generic = {
        'NO NAME', 'NONAME', 'UNTITLED', 'USB DISK', 'USB DRIVE', 'REMOVABLE',
        'TRANSCEND', 'SANDISK', 'KINGSTON', 'FAT32', 'FAT16', 'EXFAT', 'VOLUME',
        'NEW VOLUME', 'LOCAL DISK', 'DISK', 'USB', 'SD', 'DRIVE',
        'RECORDER', 'MIKLET', 'MEKALET', 'ID', 'NAME', 'LABEL', 'DEVICE'
    }
    if clean.upper() in generic:
        return None

    # Filter out single English drive letters (e.g. 'O', 'D', 'E', 'F') or 'מקלט O' (Windows drive letter artifact)
    if len(clean) == 1 and clean.isalpha() and clean.isascii():
        return None
    if re.fullmatch(r'מקלט\s+[a-zA-Z]', clean, re.IGNORECASE):
        return None

    # Check Hebrew pattern: 'מקלט X' (supports multi-word names like 'מקלט בית מדרש')
    m_heb = re.fullmatch(r'מקלט[\s_-]*(.+)?', clean)
    if m_heb:
        suffix = m_heb.group(1)
        if suffix:
            clean_suffix = re.sub(r'[\s_-]+', ' ', suffix).strip()
            return f"מקלט {clean_suffix}" if clean_suffix else clean
        return clean

    # Check English pattern: 'RECORDER X', 'REC X', 'MIKLET X'
    m_eng = re.fullmatch(r'(?:RECORDER|MIKLET|MEKALET|REC|DOK|USB)[\s_-]*([0-9]+|[a-zA-Z]|[א-ת])', clean, re.IGNORECASE)
    if m_eng:
        val = m_eng.group(1).strip()
        return f"מקלט {val}"

    # Pure number e.g. '4' or '04'
    m_num = re.fullmatch(r'0*([1-9][0-9]*)', clean)
    if m_num:
        return f"מקלט {m_num.group(1)}"

    # Hebrew words
    if any('֐' <= c <= '׿' for c in clean):
        cand = clean if clean.startswith('מקלט') else f"מקלט {clean}"
        if cand in aliases:
            return aliases[cand]
        return cand

    return clean


def resolve_recorder_folder_label(folder_name: str) -> str:
    """
    Resolves a recorder subfolder name on disk:
    - Applies custom user aliases (e.g. 'מקלט מדברה' -> 'מקלט 2').
    - Preserves custom Hebrew folder names like 'בית מדרש' without prepending 'מקלט '.
    - Normalizes raw USB/numeric/English folder names (e.g. '4', 'RECORDER 4').
    """
    raw = str(folder_name or "").strip()
    if not raw:
        return "מקלט 1"
    aliases = get_recorder_aliases()
    if raw in aliases:
        return aliases[raw]
    dec = decode_raw_label(raw)
    if dec in aliases:
        return aliases[dec]
    norm = normalize_recorder_label(raw)
    if norm and norm in aliases:
        return aliases[norm]
    if any('֐' <= c <= '׿' for c in dec) and not re.search(r'\\[xX0-7]', raw):
        return clean_user_recorder_label(dec)
    return norm or clean_user_recorder_label(dec)


def get_recorder_sources() -> Dict[str, str]:
    global _RECORDER_SOURCES_CACHE
    _ensure_legacy_migrated()
    try:
        raw = db.get_all_recorder_sources()
        cleaned: Dict[str, str] = {}
        updates: Dict[str, str] = {}
        for k, v in raw.items():
            norm = normalize_recorder_label(v) or v
            cleaned[k] = norm
            if norm != v:
                updates[k] = norm
        if updates:
            try:
                db.bulk_upsert_recorder_sources(updates)
            except Exception:
                pass
        _RECORDER_SOURCES_CACHE = dict(cleaned)
        return dict(cleaned)
    except Exception:
        _RECORDER_SOURCES_CACHE = {}
        return {}


def get_recorder_source(filename: str, filepath: Optional[Path] = None) -> Optional[str]:
    sources = get_recorder_sources()
    clean_fn = os.path.basename(filename.replace('\\', '/'))
    if clean_fn in sources:
        return normalize_recorder_label(sources[clean_fn]) or sources[clean_fn]

    # Check base filename without duplicate suffix e.g. '_1.mp3', '_2.mp3'
    base_match = re.sub(r'_\d+\.mp3$', '.mp3', clean_fn, flags=re.IGNORECASE)
    if base_match != clean_fn and base_match in sources:
        return normalize_recorder_label(sources[base_match]) or sources[base_match]

    # Try reading from ID3 tag if filepath exists (cached to avoid repeat network reads)
    if clean_fn not in _RECORDER_NEGATIVE_CACHE and filepath and filepath.exists() and filepath.suffix.lower() == ".mp3":
        try:
            from mutagen.id3 import ID3
            audio = ID3(str(filepath))
            for frame in audio.getall("TXXX"):
                if frame.desc.lower() in ("recorder", "recorder_name", "מקלט"):
                    val = str(frame.text[0]).strip()
                    if val:
                        norm = normalize_recorder_label(val) or val
                        set_recorder_source(clean_fn, norm)
                        return norm
            _RECORDER_NEGATIVE_CACHE.add(clean_fn)
        except Exception:
            _RECORDER_NEGATIVE_CACHE.add(clean_fn)

    return None


def set_recorder_source(filename: str, source_label: str):
    global _RECORDER_SOURCES_CACHE
    _ensure_legacy_migrated()
    clean_fn = os.path.basename(filename.replace('\\', '/'))
    clean_lbl = normalize_recorder_label(source_label) or source_label.strip()
    db.upsert_recorder_source(clean_fn, clean_lbl)
    _RECORDER_NEGATIVE_CACHE.discard(clean_fn)
    if _RECORDER_SOURCES_CACHE is not None:
        _RECORDER_SOURCES_CACHE[clean_fn] = clean_lbl


def migrate_recorder_folder_on_disk(old_label: str, new_label: str):
    """
    Automatically renames/migrates recorder folders on disk in 'שיעורי השבוע'
    and local staging buffers whenever a recorder is renamed or edited.
    Moves all audio files from old folder(s) to the new folder without overwriting
    existing files, and removes old folders ONLY when genuinely empty.
    """
    if not old_label or not new_label or str(old_label).strip() == str(new_label).strip():
        return

    clean_new = clean_user_recorder_label(new_label)
    norm_old = normalize_recorder_label(old_label) or str(old_label).strip()

    # Collect old variants
    old_variants = set()
    for raw in [old_label, norm_old, decode_raw_label(old_label)]:
        if raw:
            r_str = str(raw).strip()
            old_variants.add(r_str)
            old_variants.add(r_str.lower())
    num_m = re.search(r'(\d+)', str(old_label))
    if num_m:
        old_variants.add(num_m.group(1))
        old_variants.add(f"מקלט {num_m.group(1)}")

    dirs_to_check = []
    try:
        s_dir = config.get_final_target_dir()
        if s_dir and s_dir.exists():
            dirs_to_check.append(s_dir)
    except Exception:
        pass
    if config.LOCAL_STAGING_DIR.exists() and config.LOCAL_STAGING_DIR not in dirs_to_check:
        dirs_to_check.append(config.LOCAL_STAGING_DIR)
    if config.NETWORK_TARGET_DIR.exists() and config.NETWORK_TARGET_DIR not in dirs_to_check:
        dirs_to_check.append(config.NETWORK_TARGET_DIR)

    for base_dir in dirs_to_check:
        try:
            target_new_dir = base_dir / clean_new

            # 1. Scan for matching existing subdirectories to migrate
            with os.scandir(str(base_dir)) as it:
                for entry in list(it):
                    if entry.is_dir() and not entry.name.startswith("."):
                        entry_norm = normalize_recorder_label(entry.name) or entry.name
                        entry_dec = decode_raw_label(entry.name)
                        is_match = (
                            entry.name in old_variants or
                            entry.name.lower() in old_variants or
                            entry_norm in old_variants or
                            entry_dec in old_variants or
                            entry_norm == norm_old or
                            entry_dec == norm_old
                        )
                        if is_match and entry.name != clean_new:
                            old_dir = Path(entry.path)
                            print(f"[Recorder Migration] Moving folder {old_dir.name} -> {clean_new}...")

                            # If target folder doesn't exist yet, rename directly (instantaneous)
                            if not target_new_dir.exists():
                                try:
                                    os.rename(str(old_dir), str(target_new_dir))
                                    print(f"[Recorder Migration] ✓ Direct folder rename successful: {old_dir.name} -> {clean_new}")
                                    continue
                                except Exception:
                                    target_new_dir.mkdir(parents=True, exist_ok=True)
                            else:
                                target_new_dir.mkdir(parents=True, exist_ok=True)

                            # If target already existed, move files safely without overwriting
                            with os.scandir(str(old_dir)) as sub_it:
                                for sub_item in sub_it:
                                    if sub_item.is_file():
                                        dest_file = get_unique_filepath(target_new_dir, sub_item.name)
                                        if os.path.abspath(sub_item.path) != os.path.abspath(str(dest_file)):
                                            try:
                                                os.replace(sub_item.path, str(dest_file))
                                            except Exception as e:
                                                print(f"[Recorder Migration Error] {sub_item.name}: {e}")

                            # Only remove old_dir if it is genuinely empty (NEVER delete remaining files)
                            try:
                                with os.scandir(str(old_dir)) as rem_it:
                                    is_empty = next(rem_it, None) is None
                                if is_empty:
                                    old_dir.rmdir()
                                    print(f"[Recorder Migration] Removed old folder: {old_dir.name}")
                            except Exception:
                                pass

            # 2. Check for loose files in root that belonged to this recorder
            sources = get_recorder_sources()
            updated_sources: Dict[str, str] = {}
            with os.scandir(str(base_dir)) as it:
                for entry in it:
                    if entry.is_file() and entry.name.lower().endswith(tuple(config.USB_AUDIO_EXTENSIONS)):
                        rec = sources.get(entry.name)
                        rec_norm = normalize_recorder_label(rec) if rec else None
                        if rec and (rec in old_variants or rec_norm in old_variants or rec_norm == norm_old):
                            target_new_dir.mkdir(parents=True, exist_ok=True)
                            dest_file = get_unique_filepath(target_new_dir, entry.name)
                            try:
                                os.replace(entry.path, str(dest_file))
                                updated_sources[dest_file.name] = clean_new
                                if dest_file.name != entry.name:
                                    updated_sources[entry.name] = clean_new
                            except Exception:
                                pass
            if updated_sources:
                db.bulk_upsert_recorder_sources(updated_sources)
                global _RECORDER_SOURCES_CACHE
                _RECORDER_SOURCES_CACHE = None
        except Exception as e:
            print(f"[Recorder Migration Error in {base_dir}]: {e}")


def set_all_recorders_source(old_label: str, new_label: str):
    global _RECORDER_SOURCES_CACHE
    clean_new = clean_user_recorder_label(new_label)
    save_recorder_alias(old_label, clean_new)

    # Migrate physical folders and files on disk
    migrate_recorder_folder_on_disk(old_label, clean_new)

    sources = get_recorder_sources()
    norm_old = normalize_recorder_label(old_label) or old_label.strip()
    norm_new = clean_new
    updates: Dict[str, str] = {}
    for fn, lbl in list(sources.items()):
        if lbl == norm_old or lbl == old_label or (normalize_recorder_label(lbl) == norm_old):
            sources[fn] = norm_new
            updates[fn] = norm_new

    # Also explicitly map all pending files in sorting_dir (root and 1-level subfolders) matching this recorder
    try:
        sorting_dir = config.get_final_target_dir()
        if sorting_dir and sorting_dir.exists():
            for entry in os.scandir(sorting_dir):
                if entry.is_file() and entry.name.lower().endswith(tuple(config.USB_AUDIO_EXTENSIONS)):
                    curr_lbl = sources.get(entry.name)
                    if not curr_lbl or curr_lbl == norm_old or curr_lbl == old_label or (normalize_recorder_label(curr_lbl) == norm_old):
                        sources[entry.name] = norm_new
                        updates[entry.name] = norm_new
                elif entry.is_dir() and not entry.name.startswith("."):
                    if entry.name == clean_new or entry.name == old_label or entry.name == norm_old:
                        with os.scandir(entry.path) as sub_it:
                            for sub_entry in sub_it:
                                if sub_entry.is_file() and sub_entry.name.lower().endswith(tuple(config.USB_AUDIO_EXTENSIONS)):
                                    if sources.get(sub_entry.name) != norm_new:
                                        sources[sub_entry.name] = norm_new
                                        updates[sub_entry.name] = norm_new
    except Exception:
        pass

    if updates:
        db.bulk_upsert_recorder_sources(updates)
        for fn in updates:
            _RECORDER_NEGATIVE_CACHE.discard(fn)
    _RECORDER_SOURCES_CACHE = dict(sources)


def apply_default_recorder_fixes(force: bool = False):
    """
    Ensures built-in recorder mappings (e.g. 'מקלט מדברה' -> 'מקלט 2') are synced
    in aliases, SQLite recorder_sources, and physical folders on disk.
    """
    global _DEFAULT_FIXES_APPLIED
    if _DEFAULT_FIXES_APPLIED and not force:
        return
    try:
        aliases = get_recorder_aliases()
        for old_lbl, target_lbl in DEFAULT_RECORDER_ALIASES.items():
            effective = aliases.get(old_lbl, target_lbl)
            if effective and effective != old_lbl:
                migrate_recorder_folder_on_disk(old_lbl, effective)
        _DEFAULT_FIXES_APPLIED = True
    except Exception:
        pass


def remove_recorder_source(filename: str):
    global _RECORDER_SOURCES_CACHE
    _ensure_legacy_migrated()
    clean_fn = os.path.basename(filename.replace('\\', '/'))
    db.delete_recorder_source(clean_fn)
    if _RECORDER_SOURCES_CACHE is not None:
        _RECORDER_SOURCES_CACHE.pop(clean_fn, None)


# Kept for backwards compatibility with callers/tests that inspect or reset these attributes
_NOTES_CACHE: Optional[List[Dict[str, Any]]] = None
_NOTES_CACHE_MTIME: float = 0.0
_NOTES_CACHE_TIME: float = 0.0
_NOTES_CACHE_TTL: float = 15.0


def invalidate_notes_cache():
    global _NOTES_CACHE, _NOTES_CACHE_MTIME, _NOTES_CACHE_TIME
    _NOTES_CACHE = None
    _NOTES_CACHE_MTIME = 0.0
    _NOTES_CACHE_TIME = 0.0


# In-memory folder cache (path -> (timestamp, data)) with 30-second TTL
FOLDER_CACHE: Dict[str, tuple[float, Dict[str, Any]]] = {}
CACHE_TTL_SEC = 30.0


def get_notes_data() -> List[Dict[str, Any]]:
    """Loads all student feedback notes from SQLite and auto-deletes notes older than 30 days."""
    global _NOTES_CACHE, _NOTES_CACHE_TIME
    _ensure_legacy_migrated()
    now_ts = time.time()

    try:
        notes = db.get_all_notes()
        now = datetime.now()
        valid_notes: List[Dict[str, Any]] = []
        expired_ids: List[int] = []

        for n in notes:
            created_str = n.get("created_at")
            orig_heb = n.get("hebrew_date")
            orig_time = n.get("created_time")
            needs_update = False

            if created_str:
                try:
                    dt = datetime.strptime(created_str, "%Y-%m-%d %H:%M:%S")
                    if (now - dt).days >= 30:
                        expired_ids.append(n["id"])
                        continue
                    if not n.get("hebrew_date"):
                        n["hebrew_date"] = get_hebrew_date_str(dt)
                        needs_update = True
                    if not n.get("created_time"):
                        n["created_time"] = dt.strftime("%H:%M")
                        needs_update = True
                except Exception:
                    pass

            if not n.get("hebrew_date"):
                n["hebrew_date"] = get_hebrew_date_str(now)
                needs_update = True
            if not n.get("created_time"):
                n["created_time"] = now.strftime("%H:%M")
                needs_update = True

            if needs_update and (n.get("hebrew_date") != orig_heb or n.get("created_time") != orig_time):
                try:
                    db.update_note_fields(
                        n["id"],
                        hebrew_date=n["hebrew_date"],
                        created_time=n["created_time"],
                    )
                except Exception:
                    pass

            valid_notes.append(n)

        if expired_ids:
            try:
                db.delete_notes_by_ids(expired_ids)
            except Exception:
                pass

        _NOTES_CACHE_TIME = now_ts
        _NOTES_CACHE = valid_notes
        return [dict(n) for n in valid_notes]
    except Exception:
        return []


def save_note(
    filename: str,
    original_path: str,
    note_type: str,
    description: str,
    student_name: Optional[str] = None
) -> Dict[str, Any]:
    """Saves a new note submitted by a student."""
    _ensure_legacy_migrated()
    now_dt = datetime.now()
    hebrew_date = get_hebrew_date_str(now_dt)
    new_note = {
        "id": int(time.time() * 1000),
        "filename": os.path.basename(filename.replace("\\", "/")),
        "original_path": original_path,
        "note_type": note_type,
        "description": description,
        "student_name": student_name or "תלמיד אנונימי",
        "created_at": now_dt.strftime("%Y-%m-%d %H:%M:%S"),
        "created_time": now_dt.strftime("%H:%M"),
        "hebrew_date": hebrew_date,
        "status": "open"
    }
    saved = db.insert_note(new_note)
    invalidate_notes_cache()
    return saved


def update_note_status(note_id: Any, status: str) -> bool:
    """Updates status of a note (e.g., 'resolved'). Accepts either int or str ID."""
    _ensure_legacy_migrated()
    updated = db.update_note_status(note_id, status)
    if updated:
        invalidate_notes_cache()
    return updated


def get_notes_for_file(filename: str) -> List[Dict[str, Any]]:
    """Returns open notes matching a specific filename."""
    base = os.path.basename(filename.replace('\\', '/'))
    return [n for n in get_notes_data() if os.path.basename(n.get("filename", "").replace('\\', '/')) == base and n.get("status") == "open"]


FOLDERS_CACHE_FILE = config.DATA_DIR / "folders_tree_cache.json"

IGNORED_FOLDER_EXACT = {
    "שיעורים למיון",
    "incoming",
    "needs_review",
    "lost+found",
    "$recycle.bin",
    "system volume information"
}


def is_ignored_folder_name(name: str) -> bool:
    if not name:
        return True
    clean = str(name).strip()
    if clean.startswith("."):
        return True
    if clean.lower() in IGNORED_FOLDER_EXACT:
        return True
    if "הגברת החירות" in clean:
        return True
    if "אחראי שמע" in clean:
        return True
    if "ארכיון" in clean:
        return True
    return False


def is_ignored_folder_path(rel_path: str) -> bool:
    if not rel_path:
        return False
    parts = [p.strip() for p in str(rel_path).replace("\\", "/").split("/") if p.strip()]
    return any(is_ignored_folder_name(p) for p in parts)


def get_explorer_root() -> Path:
    """
    Returns the root directory for exploring and searching folders.
    Always uses NETWORK_MOUNT_POINT (/mnt/yeshiva_share) if accessible,
    falling back to get_final_target_dir() or LOCAL_STAGING_DIR.
    """
    if config.NETWORK_MOUNT_POINT.exists() and config.NETWORK_MOUNT_POINT.is_dir():
        try:
            with os.scandir(str(config.NETWORK_MOUNT_POINT)) as it:
                for entry in it:
                    if not entry.name.startswith("."):
                        return config.NETWORK_MOUNT_POINT
        except Exception:
            pass

    try:
        target = config.get_final_target_dir()
        if target.exists() and target.is_dir():
            return target
    except Exception:
        pass

    return config.LOCAL_STAGING_DIR


def list_direct_subfolders(target_path: Optional[str] = None) -> Dict[str, Any]:
    """
    Blazing fast subfolder listing using os.scandir and in-memory cache.
    Ignores non-directory files entirely to eliminate network overhead.
    Strictly enforces containment inside get_explorer_root() to prevent path traversal.
    """
    root_path = get_explorer_root()
    resolved_root = root_path.resolve()
    root_str = str(resolved_root)

    if not target_path or str(target_path).strip() == "":
        current_dir = resolved_root
    else:
        clean_target = str(target_path).strip()
        candidate_path = Path(clean_target)
        if candidate_path.is_absolute():
            resolved_candidate = candidate_path.resolve()
        else:
            rel_clean = clean_target.replace("\\", "/").lstrip("/")
            resolved_candidate = (resolved_root / rel_clean).resolve()

        if resolved_candidate.is_relative_to(resolved_root) and resolved_candidate.is_dir():
            current_dir = resolved_candidate
        else:
            current_dir = resolved_root

    current_dir_str = str(current_dir)
    if not os.path.isdir(current_dir_str):
        current_dir = resolved_root
        current_dir_str = root_str

    # Check cache
    now = time.time()
    if current_dir_str in FOLDER_CACHE:
        cached_time, cached_data = FOLDER_CACHE[current_dir_str]
        if now - cached_time < CACHE_TTL_SEC:
            return cached_data

    subfolders = []
    audio_files = []

    try:
        with os.scandir(current_dir_str) as it:
            for entry in it:
                try:
                    if entry.name.startswith("."):
                        continue
                    if entry.is_dir(follow_symlinks=False):
                        if not is_ignored_folder_name(entry.name):
                            rel_path = os.path.relpath(entry.path, root_str)
                            if not is_ignored_folder_path(rel_path):
                                subfolders.append({
                                    "name": entry.name,
                                    "rel_path": "" if rel_path == "." else rel_path,
                                    "full_path": entry.path
                                })
                    elif entry.is_file(follow_symlinks=False):
                        ext = os.path.splitext(entry.name)[1].lower()
                        if ext in [".mp3", ".wav", ".m4a", ".ogg"]:
                            audio_files.append(entry.name)
                except OSError:
                    continue
    except (PermissionError, OSError) as e:
        print(f"[Storage] Error reading dir {current_dir_str}: {e}")

    # Sort alphabetically
    subfolders.sort(key=lambda x: x["name"])

    # Calculate rel path
    rel_from_root = os.path.relpath(current_dir_str, root_str)
    current_rel = "" if rel_from_root == "." else rel_from_root
    current_name = "ראשי (שרת הישיבה)" if current_dir == resolved_root else current_dir.name

    parent_dir = current_dir.parent
    parent_path = (
        str(parent_dir)
        if (current_dir != resolved_root and parent_dir.is_relative_to(resolved_root))
        else None
    )

    result = {
        "current_full_path": current_dir_str,
        "current_rel_path": current_rel,
        "current_name": current_name,
        "parent_path": parent_path,
        "is_root": current_dir == resolved_root,
        "subfolders": subfolders,
        "audio_files": sorted(audio_files),
        "root_full_path": root_str
    }

    # Store in cache
    FOLDER_CACHE[current_dir_str] = (now, result)
    return result


_ALL_FOLDERS_CACHE = None
_ALL_FOLDERS_CACHE_TIME = 0.0
_IS_CRAWLING_FOLDERS = False
ALL_FOLDERS_CACHE_TTL = 300.0  # 5 minutes


def _crawl_all_folders_worker():
    global _ALL_FOLDERS_CACHE, _ALL_FOLDERS_CACHE_TIME, _IS_CRAWLING_FOLDERS
    try:
        root_path = get_explorer_root()
        root_str = str(root_path)
        if not os.path.isdir(root_str):
            return

        folders = []

        # Recursively traverse all subfolders across all directory levels
        for root, dirs, _ in os.walk(root_str, followlinks=False):
            dirs[:] = [
                d for d in dirs
                if not is_ignored_folder_name(d)
            ]

            for d in dirs:
                full_d = os.path.join(root, d)
                try:
                    rel_d = os.path.relpath(full_d, root_str).replace("\\", "/")
                    if is_ignored_folder_path(rel_d):
                        continue
                    parts = [p for p in rel_d.split("/") if p]
                    breadcrumb = " ❯ ".join(parts)
                    folders.append({
                        "name": d,
                        "rel_path": rel_d,
                        "full_path": full_d,
                        "breadcrumb": breadcrumb
                    })
                except Exception:
                    pass

        # Only update cache if folders were discovered
        if folders:
            _ALL_FOLDERS_CACHE = folders
            _ALL_FOLDERS_CACHE_TIME = time.time()
            tmp_file = (
                FOLDERS_CACHE_FILE.parent
                / f".{FOLDERS_CACHE_FILE.name}.{os.getpid()}.{threading.get_ident()}.tmp"
            )
            try:
                FOLDERS_CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
                with open(tmp_file, "w", encoding="utf-8") as f:
                    json.dump(folders, f, ensure_ascii=False)
                os.replace(str(tmp_file), str(FOLDERS_CACHE_FILE))
            except Exception as save_err:
                try:
                    if tmp_file.exists():
                        tmp_file.unlink()
                except OSError:
                    pass
                print(f"[Storage] Could not persist folders tree cache: {save_err}")
    except Exception as e:
        print(f"[Storage] Error during folder crawl: {e}")
    finally:
        _IS_CRAWLING_FOLDERS = False


def start_folder_cache_prewarm() -> None:
    """Starts background folder tree cache pre-warming (intended for FastAPI lifespan startup)."""
    global _IS_CRAWLING_FOLDERS
    if not _IS_CRAWLING_FOLDERS:
        _IS_CRAWLING_FOLDERS = True
        threading.Thread(target=_crawl_all_folders_worker, daemon=True).start()


def get_all_folders_flat() -> List[Dict[str, Any]]:
    """
    Crawls the root folder and builds a flat list of all navigable directories and sub-directories.
    Uses memory cache + persistent disk cache to guarantee instant search across thousands of subfolders.
    """
    global _ALL_FOLDERS_CACHE, _ALL_FOLDERS_CACHE_TIME, _IS_CRAWLING_FOLDERS
    now = time.time()

    # 1. In-memory cache hit if populated
    if _ALL_FOLDERS_CACHE and len(_ALL_FOLDERS_CACHE) > 0:
        if (now - _ALL_FOLDERS_CACHE_TIME) > ALL_FOLDERS_CACHE_TTL and not _IS_CRAWLING_FOLDERS:
            _IS_CRAWLING_FOLDERS = True
            threading.Thread(target=_crawl_all_folders_worker, daemon=True).start()
        return _ALL_FOLDERS_CACHE

    # 2. Persistent disk cache hit
    if FOLDERS_CACHE_FILE.exists():
        try:
            with open(FOLDERS_CACHE_FILE, "r", encoding="utf-8") as f:
                disk_folders = json.load(f)
                if disk_folders and len(disk_folders) > 0:
                    disk_folders = [
                        f for f in disk_folders
                        if not is_ignored_folder_name(f.get("name", ""))
                        and not is_ignored_folder_path(f.get("rel_path", ""))
                    ]
                    _ALL_FOLDERS_CACHE = disk_folders
                    _ALL_FOLDERS_CACHE_TIME = FOLDERS_CACHE_FILE.stat().st_mtime
                    if (now - _ALL_FOLDERS_CACHE_TIME) > ALL_FOLDERS_CACHE_TTL and not _IS_CRAWLING_FOLDERS:
                        _IS_CRAWLING_FOLDERS = True
                        threading.Thread(target=_crawl_all_folders_worker, daemon=True).start()
                    return _ALL_FOLDERS_CACHE
        except Exception:
            pass

    # 3. Synchronous crawl if cache is empty
    _IS_CRAWLING_FOLDERS = True
    _crawl_all_folders_worker()
    return _ALL_FOLDERS_CACHE or []


def search_folders(query: str, limit: int = 100) -> List[Dict[str, Any]]:
    """
    Searches for folders and subfolders matching the given query across all directory depths.
    Supports multi-word queries (e.g. 'הרב אורי', 'עיון בבא מציעא', 'תשפד').
    Prioritizes exact subfolder name matches, then subfolder prefix, then path breadcrumb matches.
    """
    clean_q = query.strip().lower()
    if not clean_q:
        return []

    words = [w for w in clean_q.split() if w]
    all_folders = get_all_folders_flat()

    exact_name = []
    starts_with_name = []
    contains_name = []
    path_matches = []

    for f in all_folders:
        if is_ignored_folder_name(f.get("name", "")) or is_ignored_folder_path(f.get("rel_path", "")):
            continue

        fn_lower = f["name"].lower()
        rel_lower = f["rel_path"].lower()

        # Check if all query words appear in the name or the full relative path
        if not all(w in rel_lower for w in words):
            continue

        if fn_lower == clean_q:
            exact_name.append(f)
        elif fn_lower.startswith(clean_q):
            starts_with_name.append(f)
        elif all(w in fn_lower for w in words):
            contains_name.append(f)
        else:
            path_matches.append(f)

    # Sort results
    exact_name.sort(key=lambda x: len(x["rel_path"]))
    starts_with_name.sort(key=lambda x: (len(x["name"]), x["name"]))
    contains_name.sort(key=lambda x: (len(x["name"]), x["name"]))
    path_matches.sort(key=lambda x: (len(x["rel_path"]), x["rel_path"]))

    results = (exact_name + starts_with_name + contains_name + path_matches)[:limit]
    return results


def _get_allowed_folder_roots() -> List[Path]:
    roots: List[Path] = []
    for candidate in (
        get_explorer_root(),
        config.DATA_DIR,
        config.NETWORK_MOUNT_POINT,
        config.NETWORK_UPLOAD_MOUNT,
    ):
        if candidate is None:
            continue
        try:
            resolved = Path(candidate).resolve()
            if resolved not in roots:
                roots.append(resolved)
        except OSError:
            pass
    return roots


def create_new_folder(base_folder: str, new_folder_name: str) -> str:
    """
    Creates a new folder inside base_folder and clears cache.
    Rejects path traversal segments ('.', '..', path separators) and enforces
    that both base_folder and the resulting target stay inside allowed roots.
    """
    raw_name = (new_folder_name or "").strip()
    if not raw_name:
        raise ValueError("שם התיקייה אינו יכול להיות ריק")
    if "/" in raw_name or "\\" in raw_name or "\x00" in raw_name or raw_name in (".", ".."):
        raise ValueError("שם התיקייה אינו חוקי")

    if not base_folder or not str(base_folder).strip():
        raise ValueError("תיקיית הבסיס אינה חוקית")

    base_resolved = Path(base_folder).resolve()
    allowed_roots = _get_allowed_folder_roots()
    if not any(base_resolved.is_relative_to(root) for root in allowed_roots):
        raise ValueError("נתיב תיקיית הבסיס מחוץ לתיקיות המותרות")

    target_path = (base_resolved / raw_name).resolve()
    if target_path.parent != base_resolved or not any(
        target_path.is_relative_to(root) for root in allowed_roots
    ):
        raise ValueError("נתיב התיקייה החדשה מחוץ לתיקיות המותרות")

    os.makedirs(str(target_path), exist_ok=True)

    # Invalidate cache for base folder and global search cache
    FOLDER_CACHE.pop(base_folder, None)
    FOLDER_CACHE.pop(str(base_resolved), None)
    global _ALL_FOLDERS_CACHE
    _ALL_FOLDERS_CACHE = None
    return str(target_path)
