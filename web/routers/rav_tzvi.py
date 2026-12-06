import html
import mimetypes
import os
import re
import secrets
import time
import unicodedata
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse

import config
from web import auth
from web.services import doc_viewer, locator, streaming

router = APIRouter()

BASE_WEB_DIR = Path(__file__).resolve().parent.parent
TEMPLATES_DIR = BASE_WEB_DIR / "templates"
STATIC_DIR = BASE_WEB_DIR / "static"

STREAMING_TOKENS: Dict[str, Dict[str, Any]] = {}

_RAV_TZVI_SOURCES_CACHE: Optional[Dict[str, Dict[str, Any]]] = None
_RAV_TZVI_CACHE_TIME: float = 0.0
RAV_TZVI_CACHE_TTL: float = 600.0  # Cache sources for 10 minutes to prevent constant SMB share re-scanning

_RAV_TZVI_BROWSE_CACHE: Dict[str, Tuple[float, Dict[str, Any]]] = {}
RAV_TZVI_BROWSE_CACHE_TTL: float = 5.0

_RAV_TZVI_SEARCH_CACHE: Dict[str, Tuple[float, Dict[str, Any]]] = {}
_RAV_TZVI_CATALOG_CACHE: Optional[List[Dict[str, Any]]] = None
_RAV_TZVI_CATALOG_TIME: float = 0.0
RAV_TZVI_CATALOG_TTL: float = 900.0


def is_rav_tzvi_name(name: str) -> bool:
    """
    Safely determines if a directory name refers to Rav Tzvi Kostiner.
    Matches: 'הרב צבי קוסטינר', 'הרב צבי', 'מו"ר הרב צבי', 'קוסטינר', 'שיעורי הרב צבי', etc.
    Strictly excludes: 'הרב צבי יהודה' or other rabbis.
    """
    if not name:
        return False
    clean = unicodedata.normalize("NFC", name).strip()
    clean_norm = clean.replace("״", '"').replace("''", '"').replace("׳", "'")
    if "יהודה" in clean_norm or "אריה" in clean_norm:
        return False
    if "קוסטינר" in clean_norm:
        return True
    if "צבי" in clean_norm and any(w in clean_norm for w in ["הרב", "מור", 'מו"ר', "שיעורי", "רב"]):
        return True
    if "ראש הישיבה" in clean_norm:
        return True
    return False


def find_rav_tzvi_in_folder(folder: Path) -> Optional[Path]:
    """Finds Rav Tzvi Kostiner's folder inside a given semester or year folder."""
    if not folder.exists() or not folder.is_dir():
        return None

    # Exclude non-semester collections
    if "רבנים שונים" in folder.name or "הגברת החירות" in folder.name or "מפלג" in folder.name:
        return None

    # 0. Check if folder itself IS Rav Tzvi's folder
    if is_rav_tzvi_name(folder.name):
        return folder

    # 1. Exact canonical path: folder / "רבני הישיבה" / "הרב צבי קוסטינר"
    for r_name in ["רבני הישיבה", "רבנים"]:
        r_dir = folder / r_name
        if r_dir.exists() and r_dir.is_dir():
            for rav_name in ["הרב צבי קוסטינר - ניהול בלבד", "הרב צבי קוסטינר", "הרב קוסטינר"]:
                cand = r_dir / rav_name
                if cand.exists() and cand.is_dir():
                    return cand
            try:
                for rabbi in r_dir.iterdir():
                    if rabbi.is_dir() and is_rav_tzvi_name(rabbi.name):
                        return rabbi
            except Exception:
                pass

    # 2. Check inside any rabbis subfolder ("רבני הישיבה", "רבנים", etc.)
    try:
        for sub in folder.iterdir():
            if sub.is_dir() and ("רבני" in sub.name or "רבנים" in sub.name):
                for rabbi in sub.iterdir():
                    if rabbi.is_dir() and is_rav_tzvi_name(rabbi.name):
                        return rabbi
    except Exception:
        pass

    # 3. Direct folder search for Rav Tzvi inside folder
    try:
        for sub in folder.iterdir():
            if sub.is_dir() and is_rav_tzvi_name(sub.name):
                return sub
    except Exception:
        pass

    return None


def find_rav_tzvi_archive(base_mount: Path) -> Optional[Path]:
    """Finds Rav Tzvi's archive folder on the network share."""
    archive_candidates = [
        base_mount / "ארכיון שיעורי הישיבה",
        base_mount / "ארכיון",
        base_mount / "ארכיון שיעורים",
    ]
    archive_base = None
    for ac in archive_candidates:
        if ac.exists() and ac.is_dir():
            archive_base = ac
            break

    if not archive_base:
        try:
            for item in base_mount.iterdir():
                if item.is_dir() and "ארכיון" in item.name:
                    archive_base = item
                    break
        except Exception:
            pass

    if not archive_base:
        return None

    # 1. Check under "רבני הישיבה" or "רבנים"
    for r_name in ["רבני הישיבה", "רבנים"]:
        r_dir = archive_base / r_name
        if r_dir.exists() and r_dir.is_dir():
            for d in r_dir.iterdir():
                if d.is_dir() and "קוסטינר" in d.name and "ניהול" in d.name and "אריה" not in d.name:
                    return d
            for d in r_dir.iterdir():
                if d.is_dir() and is_rav_tzvi_name(d.name):
                    return d

    # 2. Check directly under archive_base
    try:
        for d in archive_base.iterdir():
            if d.is_dir() and "קוסטינר" in d.name and "ניהול" in d.name and "אריה" not in d.name:
                return d
        for d in archive_base.iterdir():
            if d.is_dir() and is_rav_tzvi_name(d.name):
                return d
    except Exception:
        pass

    return None


def find_noam_folder(base_mount: Path) -> Optional[Path]:
    """Finds Mifleget Noam folder strictly on the network share."""
    if not (base_mount.exists() and base_mount.is_dir()):
        return None

    for cand_name in ["מפלגת נעם", "מפלגת נועם", "שיעורי מפלגת נעם", "שיעורי מפלגת נועם", "נעם", "נועם"]:
        cand = base_mount / cand_name
        if cand.exists() and cand.is_dir():
            return cand

    try:
        for item in base_mount.iterdir():
            if item.is_dir() and not item.name.startswith("."):
                name = item.name
                if "לנדאו" in name or "הרב" in name:
                    continue
                if "מפלגת נעם" in name or "מפלגת נועם" in name or ("נעם" in name and "אבינועם" not in name):
                    return item
    except Exception:
        pass

    return None


def get_rav_tzvi_sources() -> Dict[str, Dict[str, Any]]:
    """
    Dynamically scans the network share to discover Rav Tzvi's current zman folder
    (e.g., 'אלול התשפ''ו' or 'שנת התשפ''ז') and the Archive folder.
    Cached for 10 minutes to prevent hammering the SMB network mount.
    """
    global _RAV_TZVI_SOURCES_CACHE, _RAV_TZVI_CACHE_TIME
    now = time.time()
    if _RAV_TZVI_SOURCES_CACHE is not None and (now - _RAV_TZVI_CACHE_TIME) < RAV_TZVI_CACHE_TTL:
        return _RAV_TZVI_SOURCES_CACHE

    sources: Dict[str, Dict[str, Any]] = {}
    is_mounted = locator.is_network_share_mounted()
    base_mount = config.NETWORK_MOUNT_POINT if is_mounted else config.LOCAL_STAGING_DIR
    print(f"[Rav Tzvi] Scanning sources in base_mount: {base_mount} (is_network_share_mounted={is_mounted})")

    EXCLUDED = {
        "ארכיון שיעורי הישיבה",
        "ארכיון",
        "שיעורים למיון",
        "אחראי שמע",
        "רבנים שונים",
        "על הגברת החירות [פלאפונים וכו'] - רבנים שונים",
        "מפלגת נעם",
        "מפלגת נועם",
        "lost+found",
        "$RECYCLE.BIN",
        "System Volume Information",
    }

    if is_mounted and base_mount.exists() and base_mount.is_dir():
        # 1. Dynamically scan all semester and year folders in base_mount
        try:
            for item in sorted(base_mount.iterdir(), key=lambda x: x.name, reverse=True):
                if (
                    item.is_dir()
                    and not item.name.startswith(".")
                    and item.name not in EXCLUDED
                    and "רבנים שונים" not in item.name
                    and "מפלג" not in item.name
                    and "נעם" not in item.name
                    and "נועם" not in item.name
                ):
                    rt_folder = find_rav_tzvi_in_folder(item)
                    if rt_folder:
                        slug = re.sub(r"[^a-zA-Z0-9_\u0590-\u05FF]", "_", item.name).strip("_")
                        key = f"current_{slug}"
                        sources[key] = {
                            "display_name": f"שיעורים שוטפים ({item.name})",
                            "path": rt_folder,
                        }
        except Exception as e:
            print(f"[Rav Tzvi] Error scanning base_mount: {e}")

        # 2. Archive of Rav Tzvi
        arch = find_rav_tzvi_archive(base_mount)
        if arch:
            sources["archive"] = {
                "display_name": "ארכיון שיעורי הרב צבי",
                "path": arch,
            }

    # Local Rav Tzvi folder: show if it has files, or if nothing else was found
    local_dir = config.RAV_TZVI_DIR
    local_has_items = False
    if local_dir.exists() and local_dir.is_dir():
        try:
            local_has_items = any(not e.name.startswith(".") for e in local_dir.iterdir())
        except Exception:
            pass
    if local_has_items or not sources:
        local_dir.mkdir(parents=True, exist_ok=True)
        sources["local"] = {
            "display_name": "שיעורי הרב צבי (מקומי)",
            "path": local_dir,
        }

    print(f"[Rav Tzvi] Discovered library sources: {list(sources.keys())}")
    _RAV_TZVI_SOURCES_CACHE = sources
    _RAV_TZVI_CACHE_TIME = now
    return sources


def resolve_rav_tzvi_path(subpath: str = "") -> Tuple[Optional[Path], Optional[str], Optional[Path]]:
    """
    Resolves virtual subpath to an actual filesystem Path.
    Enforces containment within the section base directory (blocking `..` traversal and symlink escapes).
    Returns: (actual_path, root_key, base_root_path)
    If subpath is empty, returns (None, None, None) which signals the Root View.
    """
    if not subpath or subpath.strip() == "" or subpath == ".":
        return None, None, None

    raw_parts = [p for p in subpath.replace("\\", "/").strip("/").split("/") if p and p != "."]
    if not raw_parts:
        return None, None, None

    if any(p == ".." for p in raw_parts):
        raise HTTPException(status_code=403, detail="Forbidden: path traversal detected")

    root_key = raw_parts[0]
    rel_parts = raw_parts[1:]

    sources = get_rav_tzvi_sources()
    if root_key not in sources:
        raise HTTPException(status_code=404, detail="Library section not found")

    base = sources[root_key]["path"]
    if not rel_parts:
        return base, root_key, base

    target = base.joinpath(*rel_parts)
    try:
        resolved_base = base.resolve()
        resolved_target = target.resolve()
        if not resolved_target.is_relative_to(resolved_base):
            raise HTTPException(status_code=403, detail="Forbidden: path escapes library root")
    except HTTPException:
        raise
    except OSError:
        raise HTTPException(status_code=403, detail="Forbidden: invalid path")

    return target, root_key, base


def get_rav_tzvi_catalog() -> List[Dict[str, Any]]:
    """
    Builds a lightweight in-memory catalog of all playable files and folders in Rav Tzvi sources.
    Cached for 15 minutes to guarantee sub-millisecond search responses without touching SMB.
    """
    global _RAV_TZVI_CATALOG_CACHE, _RAV_TZVI_CATALOG_TIME
    now = time.time()
    if _RAV_TZVI_CATALOG_CACHE is not None and (now - _RAV_TZVI_CATALOG_TIME) < RAV_TZVI_CATALOG_TTL:
        return _RAV_TZVI_CATALOG_CACHE

    sources = get_rav_tzvi_sources()
    catalog: List[Dict[str, Any]] = []

    for root_key, info in sources.items():
        base_path = info["path"]
        if not base_path.exists():
            continue
        base_str = str(base_path)
        display_root = info["display_name"]

        try:
            for root, dirs, filenames in os.walk(base_str):
                dirs[:] = [
                    d
                    for d in dirs
                    if not d.startswith(".") and d not in ("$RECYCLE.BIN", "System Volume Information", "lost+found")
                ]

                rel = os.path.relpath(root, base_str).replace("\\", "/")
                if rel == ".":
                    rel = ""

                for d in dirs:
                    d_rel = f"{rel}/{d}".strip("/")
                    item_subpath = f"{root_key}/{d_rel}"
                    parent_display = f"{display_root} / {rel}" if rel else display_root
                    catalog.append({
                        "is_dir": True,
                        "name": d,
                        "name_lower": d.lower(),
                        "subpath": item_subpath,
                        "folder_path": parent_display,
                    })

                for f in filenames:
                    if f.startswith(".") or f == "Thumbs.db":
                        continue
                    ext = os.path.splitext(f)[1].lower()
                    if ext in config.SUPPORTED_MEDIA_EXTENSIONS:
                        is_video = ext in config.SUPPORTED_VIDEO_EXTENSIONS
                        is_doc = hasattr(config, "SUPPORTED_DOCUMENT_EXTENSIONS") and ext in config.SUPPORTED_DOCUMENT_EXTENSIONS
                        is_image = hasattr(config, "SUPPORTED_IMAGE_EXTENSIONS") and ext in config.SUPPORTED_IMAGE_EXTENSIONS
                        f_rel = f"{rel}/{f}".strip("/")
                        item_subpath = f"{root_key}/{f_rel}"
                        parent_display = f"{display_root} / {rel}" if rel else display_root
                        full_f_path = os.path.join(root, f)
                        try:
                            f_stat = os.stat(full_f_path)
                            size_mb = round(f_stat.st_size / (1024 * 1024), 2)
                            mtime = datetime.fromtimestamp(f_stat.st_mtime).isoformat()
                        except OSError:
                            size_mb = 0.0
                            mtime = ""
                        catalog.append({
                            "is_dir": False,
                            "filename": f,
                            "name_lower": f.lower(),
                            "subpath": item_subpath,
                            "folder_path": parent_display,
                            "size_mb": size_mb,
                            "modified_at": mtime,
                            "is_video": is_video,
                            "is_doc": is_doc,
                            "is_image": is_image,
                        })
        except Exception as e:
            print(f"[Rav Tzvi Catalog Error in {root_key}]: {e}")

    _RAV_TZVI_CATALOG_CACHE = catalog
    _RAV_TZVI_CATALOG_TIME = now
    return catalog


# ==========================================
# Rav Tzvi Portal & API Routes
# ==========================================


@router.get("/rav-tzvi")
def rav_tzvi_page():
    """Serves the Explorer-like Protected Streamer for Rav Tzvi Kostiner's Shiurim."""
    for candidate in [STATIC_DIR / "rav_tzvi.html", TEMPLATES_DIR / "rav_tzvi.html"]:
        if candidate.exists():
            return FileResponse(str(candidate))
    return HTMLResponse("<h1>Rav Tzvi Library Loading... (rav_tzvi.html not found)</h1>", status_code=404)


@router.post("/api/rav-tzvi/token")
def get_stream_token(file: str = Query(..., description="Relative file subpath")):
    token = secrets.token_urlsafe(16)
    # Token valid for 8 hours (prevents drops during long lessons and pauses)
    STREAMING_TOKENS[token] = {"file": file, "expires": datetime.now() + timedelta(hours=8)}

    # Cleanup expired tokens older than 8 hours
    now = datetime.now()
    expired = [t for t, data in list(STREAMING_TOKENS.items()) if data["expires"] < now]
    for t in expired:
        STREAMING_TOKENS.pop(t, None)

    return {"token": token}


@router.get("/api/rav-tzvi/browse")
def browse_rav_tzvi(subpath: str = Query("", description="Relative folder subpath")):
    """
    Browses Rav Tzvi Kostiner's protected library in an Explorer-like structure.
    Returns breadcrumbs, folders, playable media files, and network connection status.
    """
    sources = get_rav_tzvi_sources()
    target_path, root_key, base_path = resolve_rav_tzvi_path(subpath)
    is_mounted = locator.is_network_share_mounted()
    network_status = {
        "mounted": is_mounted,
        "mount_point": str(config.NETWORK_MOUNT_POINT),
        "sources_count": len([k for k in sources.keys() if k != "local"]),
    }

    # 1. Top-Level Root View (Sections: Current Semester + Archive)
    if target_path is None:
        folders = []
        for key, info in sources.items():
            p = info["path"]
            audio_count = 0
            subfolder_count = 0
            if p.exists() and p.is_dir():
                try:
                    with os.scandir(str(p)) as it:
                        for entry in it:
                            try:
                                if entry.is_file(follow_symlinks=False):
                                    ext = os.path.splitext(entry.name)[1].lower()
                                    if ext in config.SUPPORTED_MEDIA_EXTENSIONS:
                                        audio_count += 1
                                elif entry.is_dir(follow_symlinks=False) and not entry.name.startswith("."):
                                    subfolder_count += 1
                            except OSError:
                                continue
                except Exception:
                    pass
            folders.append({
                "name": info["display_name"],
                "subpath": key,
                "audio_count": audio_count,
                "subfolder_count": subfolder_count,
            })
        return {
            "current_subpath": "",
            "breadcrumbs": [{"name": "שיעורי הרב צבי", "subpath": ""}],
            "folders": folders,
            "files": [],
            "total_items": len(folders),
            "network_status": network_status,
        }

    # 2. Inside a section or folder
    if not target_path.exists() or not target_path.is_dir():
        raise HTTPException(status_code=404, detail="Directory not found")

    rel_inside_base = target_path.relative_to(base_path).as_posix()
    if rel_inside_base == ".":
        rel_inside_base = ""

    root_display = sources[root_key]["display_name"]
    breadcrumbs = [
        {"name": "שיעורי הרב צבי", "subpath": ""},
        {"name": root_display, "subpath": root_key},
    ]
    if rel_inside_base:
        parts = rel_inside_base.split("/")
        accumulated = [root_key]
        for part in parts:
            accumulated.append(part)
            breadcrumbs.append({
                "name": part,
                "subpath": "/".join(accumulated),
            })

    folders = []
    files = []

    for item in sorted(target_path.iterdir(), key=lambda x: x.name):
        if item.name.startswith(".") or item.name == "Thumbs.db":
            continue
        rel_to_base = item.relative_to(base_path).as_posix()
        item_subpath = f"{root_key}/{rel_to_base}"
        if item.is_dir():
            audio_count = 0
            subfolder_count = 0
            try:
                with os.scandir(str(item)) as it:
                    for entry in it:
                        try:
                            if entry.is_file(follow_symlinks=False):
                                ext = os.path.splitext(entry.name)[1].lower()
                                if ext in config.SUPPORTED_MEDIA_EXTENSIONS:
                                    audio_count += 1
                            elif entry.is_dir(follow_symlinks=False) and not entry.name.startswith("."):
                                subfolder_count += 1
                        except OSError:
                            continue
            except Exception:
                pass
            folders.append({
                "name": item.name,
                "subpath": item_subpath,
                "audio_count": audio_count,
                "subfolder_count": subfolder_count,
            })
        elif item.is_file():
            if item.name.startswith("~$"):
                continue
            ext = item.suffix.lower()
            if ext in config.SUPPORTED_MEDIA_EXTENSIONS:
                is_video = ext in config.SUPPORTED_VIDEO_EXTENSIONS
                is_doc = hasattr(config, "SUPPORTED_DOCUMENT_EXTENSIONS") and ext in config.SUPPORTED_DOCUMENT_EXTENSIONS
                is_image = hasattr(config, "SUPPORTED_IMAGE_EXTENSIONS") and ext in config.SUPPORTED_IMAGE_EXTENSIONS
                try:
                    stat = item.stat()
                    files.append({
                        "filename": item.name,
                        "subpath": item_subpath,
                        "size_mb": round(stat.st_size / (1024 * 1024), 2),
                        "modified_at": datetime.fromtimestamp(stat.st_mtime).isoformat(),
                        "is_video": is_video,
                        "is_doc": is_doc,
                        "is_image": is_image,
                    })
                except Exception:
                    pass

    current_sp = f"{root_key}/{rel_inside_base}".rstrip("/")
    return {
        "current_subpath": current_sp,
        "breadcrumbs": breadcrumbs,
        "folders": folders,
        "files": files,
        "total_items": len(folders) + len(files),
        "network_status": network_status,
    }


@router.get("/api/rav-tzvi/search")
def search_rav_tzvi(q: str = Query("", description="Search query across all folders")):
    """
    Lightning-fast in-memory search across all Rav Tzvi library sections.
    Relies on the 15-minute catalog cache without per-hit SMB stat calls.
    """
    query = q.strip().lower()
    if len(query) < 2:
        return {"query": q, "folders": [], "files": [], "total_items": 0}

    now = time.time()
    if query in _RAV_TZVI_SEARCH_CACHE:
        cached_time, cached_res = _RAV_TZVI_SEARCH_CACHE[query]
        if now - cached_time < 180.0:
            return cached_res

    catalog = get_rav_tzvi_catalog()
    folders = []
    files = []

    for item in catalog:
        if query in item["name_lower"]:
            if item["is_dir"]:
                folders.append({
                    "name": item["name"],
                    "subpath": item["subpath"],
                    "folder_path": item["folder_path"],
                    "audio_count": 0,
                })
            else:
                files.append({
                    "filename": item["filename"],
                    "subpath": item["subpath"],
                    "folder_path": item["folder_path"],
                    "size_mb": item["size_mb"],
                    "modified_at": item["modified_at"],
                    "is_video": item.get("is_video", False),
                    "is_doc": item.get("is_doc", False),
                    "is_image": item.get("is_image", False),
                })
            if len(folders) + len(files) >= 150:
                break

    result = {
        "query": q,
        "folders": folders,
        "files": files,
        "total_items": len(folders) + len(files),
    }
    _RAV_TZVI_SEARCH_CACHE[query] = (now, result)
    return JSONResponse(result, headers={"Cache-Control": "no-store, no-cache, must-revalidate"})


@router.get("/api/rav-tzvi/view-doc")
def view_document_rav_tzvi(
    file: str = Query(..., description="Relative file subpath"),
    token: str = Query(None),
    request: Request = None,
):
    """
    Online in-browser viewer for documents (DOCX, DOC, TXT, PDF, Images).
    Renders content in-memory without downloading the raw file to the user's computer.
    """
    if not token or token not in STREAMING_TOKENS:
        raise HTTPException(status_code=403, detail="Invalid or missing stream token")

    token_data = STREAMING_TOKENS[token]
    if token_data["file"] != file or token_data["expires"] < datetime.now():
        STREAMING_TOKENS.pop(token, None)
        raise HTTPException(status_code=403, detail="Token expired or mismatched")

    token_data["expires"] = datetime.now() + timedelta(hours=8)

    file_path, _, _ = resolve_rav_tzvi_path(file)
    if not file_path or not file_path.exists() or not file_path.is_file():
        raise HTTPException(status_code=404, detail="Document file not found")

    ext = file_path.suffix.lower()

    if ext in (".docx", ".docm", ".dotx", ".dotm"):
        html_content = doc_viewer.docx_to_html(file_path)
        return JSONResponse({
            "status": "ok",
            "type": "html",
            "filename": file_path.name,
            "html": html_content,
        })
    elif ext in (".doc", ".dot", ".rtf", ".odt", ".wps"):
        html_content = doc_viewer.extract_text_from_doc(file_path)
        return JSONResponse({
            "status": "ok",
            "type": "html",
            "filename": file_path.name,
            "html": html_content,
        })
    elif ext == ".txt":
        html_content = doc_viewer.text_to_html(file_path)
        return JSONResponse({
            "status": "ok",
            "type": "html",
            "filename": file_path.name,
            "html": html_content,
        })
    elif ext == ".pdf":
        return JSONResponse({
            "status": "ok",
            "type": "pdf",
            "filename": file_path.name,
            "stream_url": f"/api/rav-tzvi/stream?file={quote(file)}&token={token}",
        })
    elif ext in getattr(config, "SUPPORTED_IMAGE_EXTENSIONS", set()):
        return JSONResponse({
            "status": "ok",
            "type": "image",
            "filename": file_path.name,
            "stream_url": f"/api/rav-tzvi/stream?file={quote(file)}&token={token}",
        })
    else:
        return JSONResponse({
            "status": "ok",
            "type": "html",
            "filename": file_path.name,
            "html": f"<p class='doc-notice'>קובץ מסוג {html.escape(ext)} זמין לצפייה באוויר בלבד דרך האתר. הורדת הקובץ חסומה.</p>",
        })


@router.get("/api/rav-tzvi/stream")
def stream_rav_tzvi(
    file: str = Query(..., description="Relative file subpath"),
    token: str = Query(None),
    request: Request = None,
):
    """
    Protected streaming of Rav Tzvi shiurim directly from disk with Range Header support.
    Strictly disallows raw downloading of Word and text documents to protect content.
    """
    if not token or token not in STREAMING_TOKENS:
        raise HTTPException(status_code=403, detail="Invalid or missing stream token")

    token_data = STREAMING_TOKENS[token]
    if token_data["file"] != file or token_data["expires"] < datetime.now():
        STREAMING_TOKENS.pop(token, None)
        raise HTTPException(status_code=403, detail="Token expired or mismatched")

    # Slide token expiration forward on active listening by 8 hours
    token_data["expires"] = datetime.now() + timedelta(hours=8)

    file_path, _, _ = resolve_rav_tzvi_path(file)
    if not file_path or not file_path.exists() or not file_path.is_file():
        raise HTTPException(status_code=404, detail="Media file not found")

    ext = file_path.suffix.lower()

    # If document is Word/Office format, render the entire document as structured HTML directly in the browser!
    WORD_DOC_EXTENSIONS = {".docx", ".doc", ".docm", ".dotx", ".dotm", ".dot", ".rtf", ".odt", ".wps"}
    if ext in WORD_DOC_EXTENSIONS:
        if ext in (".docx", ".docm", ".dotx", ".dotm"):
            body_html = doc_viewer.docx_to_html(file_path)
        else:
            body_html = doc_viewer.extract_text_from_doc(file_path)

        page_html = doc_viewer.build_protected_doc_page(file_path.name, body_html)
        return HTMLResponse(content=page_html, status_code=200, headers={"Content-Type": "text/html; charset=utf-8"})

    is_image = ext in getattr(config, "SUPPORTED_IMAGE_EXTENSIONS", set())
    is_doc = ext in getattr(config, "SUPPORTED_DOCUMENT_EXTENSIONS", set())
    if is_image or is_doc:
        # Prevent raw downloading of any non-PDF document
        if is_doc and ext not in (".pdf", ".txt"):
            return HTMLResponse(
                content="<h2 style='text-align:center;direction:rtl;margin-top:50px;font-family:sans-serif;'>קובץ זה זמין לקריאה וצפייה בלבד דרך האתר.</h2>",
                status_code=403,
            )
        mime, _ = mimetypes.guess_type(str(file_path))
        mime = mime or "application/octet-stream"
        return FileResponse(
            path=file_path,
            media_type=mime,
            filename=file_path.name,
            content_disposition_type="inline",
        )

    return streaming.stream_audio_file(file_path, request)


@router.get("/api/rav-tzvi/debug")
def debug_rav_tzvi(request: Request, refresh: bool = False):
    if not auth.is_authenticated(request):
        raise HTTPException(status_code=401, detail="Unauthorized")

    global _RAV_TZVI_SOURCES_CACHE, _RAV_TZVI_CACHE_TIME
    if refresh:
        _RAV_TZVI_SOURCES_CACHE = None
        _RAV_TZVI_CACHE_TIME = 0.0
    sources = get_rav_tzvi_sources()
    return {
        "is_mounted": locator.is_network_share_mounted(),
        "mount_point": str(config.NETWORK_MOUNT_POINT),
        "mount_exists": config.NETWORK_MOUNT_POINT.exists(),
        "sources": {
            k: {"display_name": v["display_name"], "path": str(v["path"]), "exists": v["path"].exists()}
            for k, v in sources.items()
        },
    }
