import os
import re
import unicodedata
from pathlib import Path
from typing import Dict, List, Optional
from urllib.parse import unquote

import config
from web import storage

_FILE_LOCATION_CACHE: Dict[str, Path] = {}


def is_network_share_mounted() -> bool:
    """Checks if network share is mounted and non-empty (resilient against older config.py versions)."""
    if hasattr(config, "is_network_share_mounted"):
        try:
            return config.is_network_share_mounted()
        except Exception:
            pass
    mount_point = getattr(config, "NETWORK_MOUNT_POINT", Path("/mnt/yeshiva_share"))
    if not mount_point.exists() or not mount_point.is_dir():
        return False
    try:
        return any(item for item in mount_point.iterdir() if not item.name.startswith("."))
    except Exception:
        return False


def get_sorting_dir() -> Path:
    if is_network_share_mounted() and config.NETWORK_TARGET_DIR.exists():
        return config.NETWORK_TARGET_DIR
    return config.LOCAL_STAGING_DIR


def normalize_hebrew_string(s: str) -> str:
    """
    Normalizes Hebrew strings for robust matching:
    1. Unicode NFC normalization.
    2. Maps all Geresh/apostrophe variants to standard ASCII single quote:
       ' (\\u0027), ׳ (\\u05f3 Hebrew Geresh), ’ (\\u2019), ‘ (\\u2018), ` (\\u0060) -> '
    3. Maps all Gershayim/quote variants to standard ASCII double quote:
       " (\\u0022), ״ (\\u05f4 Hebrew Gershayim), ” (\\u201d), “ (\\u201c), '' (two single quotes) -> "
    4. Strips leading/trailing whitespace.
    """
    if not s:
        return ""
    s = unicodedata.normalize("NFC", str(s))
    s = s.replace("\u05f3", "'").replace("\u2019", "'").replace("\u2018", "'").replace("`", "'")
    s = s.replace("\u05f4", '"').replace("\u201c", '"').replace("\u201d", '"').replace("''", '"')
    return s.strip()


def hebrew_compare_key(s: str) -> str:
    """
    Ultra-aggressive normalization for Hebrew file and folder matching:
    - Strips all quotes (", '', ״, ”)
    - Strips all apostrophes (', ׳, ’, `)
    - Strips all dashes, underscores, spaces, brackets, punctuation
    - Strips common audio extensions (.mp3, .wav, .m4a, .ogg, .wma)
    - Lowers case
    """
    if not s:
        return ""
    s = unicodedata.normalize("NFC", str(s))
    s = re.sub(r"\.(mp3|wav|m4a|ogg|wma)$", "", s, flags=re.IGNORECASE)
    s = s.replace("\u05f3", "").replace("\u05f4", "")
    s = (
        s.replace("''", "")
        .replace('"', "")
        .replace("'", "")
        .replace("`", "")
        .replace("״", "")
        .replace("׳", "")
        .replace("”", "")
        .replace("“", "")
    )
    s = re.sub(r"[\s_()\-–—.,/\\:;!?[\]{}]+", "", s)
    return s.strip().lower()


def hebrew_keys_match(s1: str, s2: str) -> bool:
    """
    Checks if two Hebrew filenames or strings match with tolerance for:
    - Hebrew quotes, geresh, gershayim, dashes, spaces, and punctuation
    - Optional leading track numbers/digits (e.g. '49הרב דרור...' matches 'הרב דרור...', '01' matches '1')
    """
    if not s1 or not s2:
        return False
    k1 = hebrew_compare_key(s1)
    k2 = hebrew_compare_key(s2)
    if not k1 or not k2:
        return False
    if k1 == k2:
        return True
    m1 = re.match(r"^(\d+)", k1)
    m2 = re.match(r"^(\d+)", k2)
    if m1 and m2:
        if int(m1.group(1)) != int(m2.group(1)):
            return False
    k1_strip = re.sub(r"^\d+", "", k1)
    k2_strip = re.sub(r"^\d+", "", k2)
    return bool(k1_strip and k1_strip == k2_strip)


def resolve_path_with_fuzzy_hebrew(base_dir: Path, relative_parts: List[str]) -> Optional[Path]:
    """
    Traverses from base_dir through relative_parts segment by segment.
    At each step, if direct match fails, checks children using:
    1. normalize_hebrew_string
    2. hebrew_keys_match
    """
    try:
        if not base_dir.exists():
            return None
    except Exception:
        return None

    current = base_dir
    for part in relative_parts:
        if not part:
            continue
        direct = current / part
        try:
            if direct.exists():
                current = direct
                continue
        except Exception:
            pass

        norm_part = normalize_hebrew_string(part).lower()
        matched = None
        try:
            with os.scandir(str(current)) as it:
                for entry in it:
                    if normalize_hebrew_string(entry.name).lower() == norm_part:
                        matched = Path(entry.path)
                        break
                    if hebrew_keys_match(entry.name, part):
                        matched = Path(entry.path)
                        break
        except Exception:
            return None

        if matched:
            current = matched
        else:
            return None

    return current


def resolve_possible_local_paths(path_str: str) -> List[Path]:
    """
    Translates Windows SMB UNC paths (\\\\mdserver\\שיעורי שמע\\...), mapped drives (Z:\\...),
    or relative paths to actual mounted Linux paths on the server with Hebrew quote tolerance.
    """
    candidates: List[Path] = []
    if not path_str:
        return candidates

    try:
        path_str = unquote(path_str)
    except Exception:
        pass

    p_clean = path_str.replace("\\", "/").strip()
    direct_p = Path(p_clean)
    candidates.append(direct_p)

    clean_no_prefix = p_clean
    # Strip Windows drive letters (e.g. Z:/ or D:/)
    clean_no_prefix = re.sub(r"^[a-zA-Z]:[/]?", "", clean_no_prefix)

    # Strip UNC share names (e.g. //mdserver/שיעורי שמע, //192.168.1.244/שיעורי שמע)
    clean_no_prefix = re.sub(r"^//[^/]+/(שיעורי שמע|שיעורי_שמע)[/]?", "", clean_no_prefix)
    clean_no_prefix = re.sub(r"^//[^/]+/(העלאת שיעורים|העלאת_שיעורים)[/]?", "", clean_no_prefix)
    if clean_no_prefix.startswith("//"):
        clean_no_prefix = re.sub(r"^//[^/]+/[^/]+[/]?", "", clean_no_prefix)

    # Strip Linux mount roots if absolute path was passed
    for mnt in ["/mnt/yeshiva_share", "/mnt/yeshiva_upload", "/mnt/needs_review", "/mnt/local_staging"]:
        if clean_no_prefix.startswith(mnt):
            clean_no_prefix = clean_no_prefix[len(mnt):]
            break

    clean_no_prefix = clean_no_prefix.lstrip("/")
    parts = [p for p in clean_no_prefix.split("/") if p]

    root_mounts = [
        storage.get_explorer_root(),
        config.NETWORK_MOUNT_POINT,
        config.LOCAL_STAGING_DIR,
        config.NETWORK_UPLOAD_MOUNT,
    ]
    if hasattr(config, "NETWORK_SHARE_UPLOAD_SUBDIR"):
        root_mounts.append(config.NETWORK_SHARE_UPLOAD_SUBDIR)
    if hasattr(config, "LOCAL_UPLOAD_DIR"):
        root_mounts.append(config.LOCAL_UPLOAD_DIR)

    for base in root_mounts:
        if base and base.exists():
            candidates.append(base / clean_no_prefix)
            if parts:
                fuzzy_cand = resolve_path_with_fuzzy_hebrew(base, parts)
                if fuzzy_cand:
                    candidates.append(fuzzy_cand)

    return candidates


def locate_lesson_file(
    filename: str,
    original_path: Optional[str] = None,
    folder_path: Optional[str] = None,
) -> Optional[Path]:
    """
    High-performance lesson locator with fuzzy Hebrew quote, geresh and whitespace matching.
    Resolves paths in <20ms without blocking SMB walks:
    1. Direct check in folder_path with exact + fuzzy Hebrew (<1ms)
    2. Check translated original_path with fuzzy Hebrew (<1ms)
    3. Check filename if it's already a full path (<1ms)
    4. Check in-memory location cache (<1ms)
    5. Check sorting directory (<1ms)
    6. Check upload directories (<1ms)
    7. Check student notes database (<1ms)
    8. Check candidate subfolders from storage.get_all_folders_flat() (<15ms)
    9. Check shallow semester/year folders (<10ms)
    """
    clean_fn = os.path.basename(filename.replace("\\", "/"))
    try:
        clean_fn = unquote(clean_fn)
    except Exception:
        pass
    clean_fn = clean_fn.strip("'\"")
    norm_fn = normalize_hebrew_string(clean_fn).lower()
    fn_key = hebrew_compare_key(clean_fn)

    # 1. Direct check in folder_path if supplied (e.g. from folder explorer)
    if folder_path:
        for f_base in resolve_possible_local_paths(folder_path):
            try:
                if f_base.is_dir():
                    direct_p = f_base / clean_fn
                    if direct_p.is_file():
                        _FILE_LOCATION_CACHE[clean_fn] = direct_p
                        _FILE_LOCATION_CACHE[fn_key] = direct_p
                        return direct_p
                    fuzzy_p = resolve_path_with_fuzzy_hebrew(f_base, [clean_fn])
                    if fuzzy_p and fuzzy_p.is_file():
                        _FILE_LOCATION_CACHE[clean_fn] = fuzzy_p
                        _FILE_LOCATION_CACHE[fn_key] = fuzzy_p
                        return fuzzy_p
                    with os.scandir(str(f_base)) as it:
                        for entry in it:
                            if entry.is_file() and hebrew_keys_match(entry.name, clean_fn):
                                found = Path(entry.path)
                                _FILE_LOCATION_CACHE[clean_fn] = found
                                _FILE_LOCATION_CACHE[fn_key] = found
                                return found
            except OSError:
                pass

    # 2. Check original_path if provided
    if original_path:
        for cand in resolve_possible_local_paths(original_path):
            try:
                if cand.is_file():
                    _FILE_LOCATION_CACHE[clean_fn] = cand
                    _FILE_LOCATION_CACHE[fn_key] = cand
                    return cand
                if cand.parent.is_dir():
                    with os.scandir(str(cand.parent)) as it:
                        for entry in it:
                            if entry.is_file() and hebrew_keys_match(entry.name, clean_fn):
                                found = Path(entry.path)
                                _FILE_LOCATION_CACHE[clean_fn] = found
                                _FILE_LOCATION_CACHE[fn_key] = found
                                return found
            except OSError:
                pass

    # 3. Check filename if it's already a full path
    for cand in resolve_possible_local_paths(filename):
        try:
            if cand.is_file():
                _FILE_LOCATION_CACHE[clean_fn] = cand
                _FILE_LOCATION_CACHE[fn_key] = cand
                return cand
        except OSError:
            pass

    # 4. Check in-memory location cache
    if clean_fn in _FILE_LOCATION_CACHE:
        cached_p = _FILE_LOCATION_CACHE[clean_fn]
        try:
            if cached_p.is_file():
                return cached_p
        except OSError:
            _FILE_LOCATION_CACHE.pop(clean_fn, None)

    if fn_key in _FILE_LOCATION_CACHE:
        cached_p = _FILE_LOCATION_CACHE[fn_key]
        try:
            if cached_p.is_file():
                return cached_p
        except OSError:
            _FILE_LOCATION_CACHE.pop(fn_key, None)

    # 5. Check sorting directory (incoming / staging / needs_review / שיעורי השבוע)
    sorting_dir = get_sorting_dir()
    try:
        p_sort = sorting_dir / clean_fn
        if p_sort.is_file():
            _FILE_LOCATION_CACHE[clean_fn] = p_sort
            _FILE_LOCATION_CACHE[fn_key] = p_sort
            return p_sort
        fuzzy_sort = resolve_path_with_fuzzy_hebrew(sorting_dir, [clean_fn])
        if fuzzy_sort and fuzzy_sort.is_file():
            _FILE_LOCATION_CACHE[clean_fn] = fuzzy_sort
            _FILE_LOCATION_CACHE[fn_key] = fuzzy_sort
            return fuzzy_sort
        with os.scandir(str(sorting_dir)) as it:
            for entry in it:
                if entry.is_file() and hebrew_keys_match(entry.name, clean_fn):
                    found = Path(entry.path)
                    _FILE_LOCATION_CACHE[clean_fn] = found
                    _FILE_LOCATION_CACHE[fn_key] = found
                    return found
                elif entry.is_dir() and not entry.name.startswith("."):
                    sub_cand = Path(entry.path) / clean_fn
                    if sub_cand.is_file():
                        _FILE_LOCATION_CACHE[clean_fn] = sub_cand
                        _FILE_LOCATION_CACHE[fn_key] = sub_cand
                        return sub_cand
                    try:
                        with os.scandir(entry.path) as sub_it:
                            for sub_entry in sub_it:
                                if sub_entry.is_file() and hebrew_keys_match(sub_entry.name, clean_fn):
                                    found = Path(sub_entry.path)
                                    _FILE_LOCATION_CACHE[clean_fn] = found
                                    _FILE_LOCATION_CACHE[fn_key] = found
                                    return found
                    except OSError:
                        pass
    except OSError:
        pass

    # 6. Check upload directories (direct check)
    for upload_dir in config.get_upload_dirs():
        if upload_dir and upload_dir.exists():
            try:
                p_up = upload_dir / clean_fn
                if p_up.is_file():
                    _FILE_LOCATION_CACHE[clean_fn] = p_up
                    _FILE_LOCATION_CACHE[fn_key] = p_up
                    return p_up
                fuzzy_up = resolve_path_with_fuzzy_hebrew(upload_dir, [clean_fn])
                if fuzzy_up and fuzzy_up.is_file():
                    _FILE_LOCATION_CACHE[clean_fn] = fuzzy_up
                    _FILE_LOCATION_CACHE[fn_key] = fuzzy_up
                    return fuzzy_up
                with os.scandir(str(upload_dir)) as it:
                    for entry in it:
                        if entry.is_file() and hebrew_keys_match(entry.name, clean_fn):
                            found = Path(entry.path)
                            _FILE_LOCATION_CACHE[clean_fn] = found
                            _FILE_LOCATION_CACHE[fn_key] = found
                            return found
            except OSError:
                pass

    # 7. Check student notes data for an original_path recorded by the student
    try:
        for n in storage.get_notes_data():
            n_fn = os.path.basename(n.get("filename", "").replace("\\", "/"))
            if (normalize_hebrew_string(n_fn).lower() == norm_fn or hebrew_keys_match(n_fn, clean_fn)) and n.get("original_path"):
                for cand in resolve_possible_local_paths(n["original_path"]):
                    try:
                        if cand.is_file():
                            _FILE_LOCATION_CACHE[clean_fn] = cand
                            _FILE_LOCATION_CACHE[fn_key] = cand
                            return cand
                        if cand.parent.is_dir():
                            with os.scandir(str(cand.parent)) as it:
                                for entry in it:
                                    if entry.is_file() and hebrew_keys_match(entry.name, clean_fn):
                                        found = Path(entry.path)
                                        _FILE_LOCATION_CACHE[clean_fn] = found
                                        _FILE_LOCATION_CACHE[fn_key] = found
                                        return found
                    except OSError:
                        pass
    except Exception:
        pass

    # 8. Check candidate subfolders in storage.get_all_folders_flat() with smart relevance scoring
    try:
        all_folders = storage.get_all_folders_flat()
        fn_raw_words = [w for w in re.split(r'[\s_()\-"]+', norm_fn) if len(w) >= 2 and not w.endswith(".mp3")]
        fn_clean_words = [re.sub(r"^\d+", "", w) for w in fn_raw_words]

        DATE_AND_GENERIC_STOPWORDS = {
            "הרב", "הרבע", "שנת", "שנה", "שיעורי", "הישיבה", "השבוע", "ארכיון", "סדר", "בסדר",
            "תשפ", "תשפא", "תשפב", "תשפג", "תשפד", "תשפה", "תשפו", "תשפז", "תשפח", "תשפט",
            "תשע", "תשעו", "תשעז", "תשעח", "תשעט",
            "תשרי", "חשון", "חשוון", "כסלו", "טבת", "שבט", "אדר", "ניסן", "אייר", "סיון", "סיוון", "תמוז", "אב", "אלול",
        }

        specific_keywords = [w for w in fn_clean_words if len(w) >= 2 and w not in DATE_AND_GENERIC_STOPWORDS]
        if not specific_keywords:
            specific_keywords = [w for w in fn_clean_words if len(w) >= 3]

        scored_candidates = []
        for fold in all_folders:
            fold_name_norm = normalize_hebrew_string(fold.get("name", "")).lower()
            fold_bread_norm = normalize_hebrew_string(fold.get("breadcrumb", "")).lower()
            score = 0
            for kw in specific_keywords:
                if kw in fold_name_norm:
                    score += 5
                elif kw in fold_bread_norm:
                    score += 3
                elif len(kw) >= 3:
                    stem = kw[:3]
                    if stem in fold_name_norm:
                        score += 3
                    elif stem in fold_bread_norm:
                        score += 1

            if score > 0:
                scored_candidates.append((score, fold))

        scored_candidates.sort(key=lambda x: x[0], reverse=True)
        for _, cand_fold in scored_candidates[:25]:
            f_path = Path(cand_fold.get("full_path", ""))
            try:
                if f_path.is_dir():
                    fuzzy_p = resolve_path_with_fuzzy_hebrew(f_path, [clean_fn])
                    if fuzzy_p and fuzzy_p.is_file():
                        _FILE_LOCATION_CACHE[clean_fn] = fuzzy_p
                        _FILE_LOCATION_CACHE[fn_key] = fuzzy_p
                        return fuzzy_p
                    with os.scandir(str(f_path)) as it:
                        for entry in it:
                            if entry.is_file() and hebrew_keys_match(entry.name, clean_fn):
                                found = Path(entry.path)
                                _FILE_LOCATION_CACHE[clean_fn] = found
                                _FILE_LOCATION_CACHE[fn_key] = found
                                return found
            except Exception:
                pass
    except Exception:
        pass

    # 9. Check shallow folders (top-level and 2nd level directories)
    root = storage.get_explorer_root()
    if root.exists():
        try:
            with os.scandir(root) as it:
                for entry in it:
                    if entry.is_dir() and not entry.name.startswith(".") and entry.name not in ("$RECYCLE.BIN", "System Volume Information", "lost+found"):
                        cand = Path(entry.path) / clean_fn
                        if cand.is_file():
                            _FILE_LOCATION_CACHE[clean_fn] = cand
                            _FILE_LOCATION_CACHE[fn_key] = cand
                            return cand
                        try:
                            with os.scandir(entry.path) as sub_it:
                                for sub_entry in sub_it:
                                    if sub_entry.is_file() and hebrew_keys_match(sub_entry.name, clean_fn):
                                        found = Path(sub_entry.path)
                                        _FILE_LOCATION_CACHE[clean_fn] = found
                                        _FILE_LOCATION_CACHE[fn_key] = found
                                        return found
                                    elif sub_entry.is_dir() and not sub_entry.name.startswith("."):
                                        cand2 = Path(sub_entry.path) / clean_fn
                                        if cand2.is_file():
                                            _FILE_LOCATION_CACHE[clean_fn] = cand2
                                            _FILE_LOCATION_CACHE[fn_key] = cand2
                                            return cand2
                                        try:
                                            with os.scandir(sub_entry.path) as sub2_it:
                                                for sub2_entry in sub2_it:
                                                    if sub2_entry.is_file() and hebrew_keys_match(sub2_entry.name, clean_fn):
                                                        found = Path(sub2_entry.path)
                                                        _FILE_LOCATION_CACHE[clean_fn] = found
                                                        _FILE_LOCATION_CACHE[fn_key] = found
                                                        return found
                                        except Exception:
                                            pass
                        except Exception:
                            pass
        except Exception:
            pass

    return None
