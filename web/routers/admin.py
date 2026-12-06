import os
import re
import secrets
import time
from pathlib import Path
from typing import Any, Dict, Optional

from fastapi import APIRouter, Form, HTTPException, Query, Request, status
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel

import config
from core.file_manager import apply_id3_tags, get_unique_filepath, safe_move
from core.hebrew_date import (
    extract_hebrew_date_from_filename,
    extract_recording_datetime,
    get_hebrew_date_str,
)
from web import auth, storage
from web.services import locator, streaming

router = APIRouter()

BASE_WEB_DIR = Path(__file__).resolve().parent.parent
TEMPLATES_DIR = BASE_WEB_DIR / "templates"
templates = Jinja2Templates(directory=str(TEMPLATES_DIR))

_PENDING_LESSONS_CACHE: Optional[Dict[str, Any]] = None
_PENDING_LESSONS_CACHE_TIME: float = 0.0
_PENDING_CACHE_TTL: float = 8.0


def invalidate_pending_lessons_cache() -> None:
    global _PENDING_LESSONS_CACHE
    _PENDING_LESSONS_CACHE = None
    try:
        locator._FILE_LOCATION_CACHE.clear()
    except Exception:
        pass


def _fast_scan_dir_audio(dir_path: Path, recursive: bool = False, max_depth: int = 2) -> list[tuple[Path, os.stat_result]]:
    """High-speed audio file scanner using os.scandir with depth limit to avoid slow recursive SMB crawling."""
    results = []
    ignored = {"$RECYCLE.BIN", "System Volume Information", "lost+found", ".part_"}

    def _walk(curr: str, depth: int):
        try:
            with os.scandir(curr) as it:
                for entry in it:
                    if entry.name.startswith(".") or "smb" in entry.name.lower():
                        continue
                    try:
                        if entry.is_file(follow_symlinks=False):
                            ext = os.path.splitext(entry.name)[1].lower()
                            if ext in config.USB_AUDIO_EXTENSIONS and not any(entry.name.startswith(p) for p in ignored):
                                results.append((Path(entry.path), entry.stat(follow_symlinks=False)))
                        elif recursive and depth < max_depth and entry.is_dir(follow_symlinks=False):
                            if entry.name not in ignored and "הגברת החירות" not in entry.name:
                                _walk(entry.path, depth + 1)
                    except OSError:
                        continue
        except (OSError, PermissionError):
            pass

    _walk(str(dir_path), 0)
    return results


# ==========================================
# Auth & Portal Page Routes
# ==========================================


@router.get("/", response_class=HTMLResponse)
def index():
    return RedirectResponse(url="/admin")


@router.get("/login", response_class=HTMLResponse)
def login_page(request: Request, error: Optional[str] = None):
    return templates.TemplateResponse(
        request=request,
        name="login.html",
        context={"error": error},
    )


@router.post("/login")
def process_login(request: Request, password: str = Form(...)):
    client_ip = auth.get_client_ip(request)
    if auth.is_login_rate_limited(client_ip):
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many failed login attempts. Please try again later.",
        )

    if secrets.compare_digest(password, auth.ADMIN_PASSWORD):
        auth.clear_login_failures_for_ip(client_ip)
        session_token = auth.create_session()
        response = RedirectResponse(url="/admin", status_code=status.HTTP_302_FOUND)
        # Session cookie: deleted when browser is closed
        response.set_cookie(key=auth.COOKIE_NAME, value=session_token, httponly=True, samesite="lax")
        return response

    auth.record_login_failure(client_ip)
    return RedirectResponse(url="/login?error=1", status_code=status.HTTP_302_FOUND)


@router.get("/logout")
def logout(request: Request):
    token = request.cookies.get(auth.COOKIE_NAME)
    auth.revoke_session(token)
    response = RedirectResponse(url="/login", status_code=status.HTTP_302_FOUND)
    response.delete_cookie(key=auth.COOKIE_NAME)
    response.delete_cookie(key="yeshiva_admin_auth")
    return response


@router.get("/admin", response_class=HTMLResponse)
def admin_dashboard(request: Request):
    if not auth.is_authenticated(request):
        return RedirectResponse(url="/login")
    return templates.TemplateResponse(
        request=request,
        name="admin.html",
        context={},
    )


@router.get("/student", response_class=HTMLResponse)
def student_feedback_page(request: Request, file: Optional[str] = None):
    # Fix backslashes for Linux basename extraction
    clean_file = file.replace("\\", "/") if file else ""
    filename = os.path.basename(clean_file) if clean_file else ""
    return templates.TemplateResponse(
        request=request,
        name="student.html",
        context={
            "original_file": file or "",
            "filename": filename,
        },
    )


@router.post("/api/student/notes")
def submit_student_note(
    filename: str = Form(...),
    original_path: str = Form(""),
    description: str = Form(...),
    student_name: Optional[str] = Form(None),
):
    note = storage.save_note(
        filename=filename,
        original_path=original_path,
        note_type="הערה",
        description=description,
        student_name=student_name,
    )
    return JSONResponse({"status": "success", "note": note})


# ==========================================
# Pending Lessons, Classification & Edits
# ==========================================


@router.get("/api/lessons/pending")
def list_pending_lessons(request: Request):
    if not auth.is_authenticated(request):
        raise HTTPException(status_code=401, detail="Unauthorized")

    global _PENDING_LESSONS_CACHE, _PENDING_LESSONS_CACHE_TIME
    now_ts = time.time()
    if _PENDING_LESSONS_CACHE is not None and (now_ts - _PENDING_LESSONS_CACHE_TIME) < _PENDING_CACHE_TTL:
        return JSONResponse(_PENDING_LESSONS_CACHE)

    lessons = []
    storage.apply_default_recorder_fixes()
    existing_sources = storage.get_recorder_sources()

    # Target 1: USB Ingestion / needs_review directory
    sorting_dir = locator.get_sorting_dir()
    scan_sources = [
        (sorting_dir, "recorder", "מקלט 1", "badge-source-recorder"),
    ]

    # Target 2: Upload directory (\\mdserver\העלאת שיעורים)
    upload_dirs = config.get_upload_dirs()
    seen_paths = set()
    for u_dir in upload_dirs:
        try:
            r_path = u_dir.resolve()
            if r_path in seen_paths or r_path == sorting_dir.resolve():
                continue
            seen_paths.add(r_path)
            if u_dir.exists():
                scan_sources.append(
                    (u_dir, "upload", "העלאת שיעורים", "badge-source-upload"),
                )
        except Exception:
            continue

    # Pre-index student notes once for O(1) in-memory lookup
    open_notes = [n for n in storage.get_notes_data() if n.get("status") == "open"]
    notes_by_filename: Dict[str, list] = {}
    for n in open_notes:
        fn_clean = os.path.basename(n.get("filename", "").replace("\\", "/"))
        notes_by_filename.setdefault(fn_clean, []).append(n)

    for target_dir, source_key, source_label, source_badge_class in scan_sources:
        if not target_dir.exists():
            continue
        entries = _fast_scan_dir_audio(target_dir, recursive=True, max_depth=2)

        for f, st in entries:
            try:
                file_dt = extract_recording_datetime(f, stat_obj=st)
                correct_heb = get_hebrew_date_str(file_dt, check_sunset=False)

                curr_fn = f.name
                curr_path = f
                if source_key == "recorder":
                    # Fix any filenames with obsolete sunset-shifted Hebrew dates
                    m_prefix = re.match(r"^\(([^)]+)\)\s*(.+)$", f.name)
                    if m_prefix:
                        old_heb = m_prefix.group(1).strip()
                        rest_name = m_prefix.group(2).strip()
                        if old_heb != correct_heb and any(
                            h_month in old_heb
                            for h_month in [
                                "תשרי", "חשון", "חשוון", "כסלו", "טבת", "שבט",
                                "אדר", "ניסן", "אייר", "סיון", "סיוון", "תמוז", "אב", "אלול",
                            ]
                        ):
                            new_name = f"({correct_heb}) {rest_name}"
                            intended_path = f.parent / new_name
                            if f.resolve() != intended_path.resolve():
                                new_path = get_unique_filepath(f.parent, new_name)
                                try:
                                    os.replace(str(f), str(new_path))
                                    os.utime(str(new_path), (st.st_atime, st.st_mtime))
                                    rec_source = storage.get_recorder_source(f.name)
                                    if rec_source:
                                        storage.set_recorder_source(new_path.name, rec_source)
                                    curr_fn = new_path.name
                                    curr_path = new_path
                                except Exception:
                                    pass
                    hebrew_date = correct_heb
                else:
                    existing_heb = extract_hebrew_date_from_filename(f.name)
                    hebrew_date = existing_heb if existing_heb else correct_heb

                notes = notes_by_filename.get(curr_fn, [])

                custom_label = source_label
                if source_key == "recorder":
                    # 1. If file is already inside a recorder subfolder (e.g. שיעורי השבוע/מקלט 4/(...))
                    is_subfolder = curr_path.parent.resolve() != target_dir.resolve()
                    if is_subfolder:
                        sub_name = curr_path.parent.name
                        resolved_sub = storage.resolve_recorder_folder_label(sub_name)
                        custom_label = resolved_sub
                        if resolved_sub != sub_name:
                            try:
                                rec_sub_dir = target_dir / resolved_sub
                                rec_sub_dir.mkdir(parents=True, exist_ok=True)
                                intended_dest = rec_sub_dir / curr_fn
                                if curr_path.resolve() != intended_dest.resolve():
                                    dest_file = get_unique_filepath(rec_sub_dir, curr_fn)
                                    old_parent = curr_path.parent
                                    os.replace(str(curr_path), str(dest_file))
                                    os.utime(str(dest_file), (st.st_atime, st.st_mtime))
                                    curr_fn = dest_file.name
                                    curr_path = dest_file
                                    try:
                                        old_parent.rmdir()
                                    except Exception:
                                        pass
                            except Exception:
                                pass
                        if existing_sources.get(curr_fn) != resolved_sub:
                            storage.set_recorder_source(curr_fn, resolved_sub)
                            existing_sources[curr_fn] = resolved_sub
                    else:
                        # 2. File is loose in the root of שיעורי השבוע -> identify recorder and organize into subfolder
                        rec = storage.get_recorder_source(curr_fn, filepath=curr_path)
                        norm_rec = storage.normalize_recorder_label(rec) if rec else None
                        if norm_rec:
                            custom_label = norm_rec
                        elif rec and rec not in ("מקלט שמע", "מקלט O", "O"):
                            custom_label = rec
                        else:
                            custom_label = "מקלט 1"

                        # Move loose file into its dedicated recorder folder
                        try:
                            rec_sub_dir = target_dir / custom_label
                            rec_sub_dir.mkdir(parents=True, exist_ok=True)
                            intended_dest = rec_sub_dir / curr_fn
                            if curr_path.resolve() != intended_dest.resolve():
                                dest_file = get_unique_filepath(rec_sub_dir, curr_fn)
                                os.replace(str(curr_path), str(dest_file))
                                os.utime(str(dest_file), (st.st_atime, st.st_mtime))
                                curr_fn = dest_file.name
                                curr_path = dest_file
                        except Exception:
                            pass
                        if existing_sources.get(curr_fn) != custom_label:
                            storage.set_recorder_source(curr_fn, custom_label)
                            existing_sources[curr_fn] = custom_label

                lessons.append({
                    "filename": curr_fn,
                    "full_path": str(curr_path),
                    "size_bytes": st.st_size,
                    "size_mb": round(st.st_size / (1024 * 1024), 1),
                    "created_time": file_dt.strftime("%H:%M"),
                    "mtime": file_dt.timestamp(),
                    "hebrew_date": hebrew_date,
                    "notes": notes,
                    "source": source_key,
                    "source_label": custom_label,
                    "source_badge_class": source_badge_class,
                })
            except Exception:
                continue

    # Sort all lessons descending by mtime (newest first)
    lessons.sort(key=lambda item: item.get("mtime", 0), reverse=True)

    result_payload = {
        "status": "success",
        "lessons": lessons,
        "target_dir": str(sorting_dir),
        "upload_dir": str(upload_dirs[0]) if upload_dirs else None,
        "upload_dirs": [str(d) for d in upload_dirs],
    }
    _PENDING_LESSONS_CACHE = result_payload
    _PENDING_LESSONS_CACHE_TIME = now_ts

    return JSONResponse(result_payload)


@router.post("/api/lessons/set_recorder_source")
def set_recorder_source(
    request: Request,
    filename: Optional[str] = Form(""),
    recorder_label: str = Form(...),
    update_all: Optional[str] = Form("false"),
    old_label: Optional[str] = Form(None),
):
    if not auth.is_authenticated(request):
        raise HTTPException(status_code=401, detail="Unauthorized")

    clean_fn = os.path.basename((filename or "").replace("\\", "/"))
    clean_label = storage.clean_user_recorder_label(recorder_label)
    if not clean_label:
        clean_label = "מקלט 1"

    sorting_dir = locator.get_sorting_dir()
    is_update_all = str(update_all).lower() in ("true", "1", "yes")

    if is_update_all:
        storage.set_all_recorders_source(old_label or "מקלט שמע", clean_label)
    else:
        if clean_fn:
            storage.set_recorder_source(clean_fn, clean_label)
            try:
                curr_f = locator.locate_lesson_file(clean_fn)
                if curr_f and curr_f.is_file() and auth._is_safe_lesson_path(curr_f):
                    dest_dir = sorting_dir / clean_label
                    if auth._is_safe_lesson_path(dest_dir):
                        dest_dir.mkdir(parents=True, exist_ok=True)
                        intended_dest = dest_dir / curr_f.name
                        if curr_f.resolve() != intended_dest.resolve():
                            dest_path = get_unique_filepath(dest_dir, curr_f.name)
                            os.replace(str(curr_f), str(dest_path))
                            if dest_path.name != clean_fn:
                                storage.set_recorder_source(dest_path.name, clean_label)
                                clean_fn = dest_path.name
            except Exception:
                pass

    invalidate_pending_lessons_cache()
    return JSONResponse({"status": "success", "filename": clean_fn, "recorder_label": clean_label})


@router.post("/api/lessons/set_hebrew_date")
def set_lesson_hebrew_date(
    request: Request,
    filename: str = Form(...),
    hebrew_date: str = Form(...),
):
    if not auth.is_authenticated(request):
        raise HTTPException(status_code=401, detail="Unauthorized")

    clean_fn = os.path.basename(filename.replace("\\", "/"))
    clean_date = hebrew_date.strip().replace("/", "-").replace("\\", "-")
    if not clean_date:
        raise HTTPException(status_code=400, detail="Hebrew date cannot be empty")

    file_path = locator.locate_lesson_file(clean_fn)
    if not file_path or not file_path.exists():
        raise HTTPException(status_code=404, detail="File not found")
    if not auth._is_safe_lesson_path(file_path):
        raise HTTPException(status_code=403, detail="Forbidden: file path is outside allowed directories")

    m = re.match(r"^\(([^)]+)\)\s*(.+)$", file_path.name)
    if m:
        new_name = f"({clean_date}) {m.group(2)}"
    else:
        new_name = f"({clean_date}) {file_path.name}"

    intended_path = file_path.parent / new_name
    try:
        if file_path.resolve() != intended_path.resolve():
            new_path = get_unique_filepath(file_path.parent, new_name)
            os.replace(str(file_path), str(new_path))
            actual_new_name = new_path.name
        else:
            actual_new_name = file_path.name

        rec = storage.get_recorder_source(file_path.name)
        if rec:
            storage.set_recorder_source(actual_new_name, rec)
        invalidate_pending_lessons_cache()
        return JSONResponse({
            "status": "success",
            "old_filename": clean_fn,
            "new_filename": actual_new_name,
            "hebrew_date": clean_date,
        })
    except Exception as e:
        return JSONResponse({"status": "error", "message": str(e)}, status_code=500)


@router.get("/api/audio/stream")
def stream_audio(request: Request, filename: str = Query(...), source_path: Optional[str] = Query(None)):
    if not auth.is_authenticated(request):
        raise HTTPException(status_code=401, detail="Unauthorized")

    file_path = None
    if source_path:
        p = Path(source_path)
        try:
            if p.is_file():
                if not auth._is_safe_lesson_path(p):
                    raise HTTPException(status_code=403, detail="Forbidden: file path is outside allowed directories")
                file_path = p
        except HTTPException:
            raise
        except Exception:
            pass

    if not file_path:
        file_path = locator.locate_lesson_file(source_path or filename, original_path=source_path)

    if not file_path or not file_path.exists() or not file_path.is_file():
        raise HTTPException(status_code=404, detail="File not found")
    if not auth._is_safe_lesson_path(file_path):
        raise HTTPException(status_code=403, detail="Forbidden: file path is outside allowed directories")

    return streaming.stream_audio_file(file_path, request)


# ==========================================
# Folders API
# ==========================================


class FolderListRequest(BaseModel):
    path: Optional[str] = None


@router.post("/api/folders/list")
def api_list_folders_post(request: Request, body: FolderListRequest):
    if not auth.is_authenticated(request):
        raise HTTPException(status_code=401, detail="Unauthorized")

    data = storage.list_direct_subfolders(body.path)
    return JSONResponse({"status": "success", **data})


@router.get("/api/folders/search")
def api_search_folders(request: Request, q: str = Query("", description="Folder search query")):
    if not auth.is_authenticated(request):
        raise HTTPException(status_code=401, detail="Unauthorized")

    results = storage.search_folders(q)
    return JSONResponse({"status": "success", "results": results, "query": q})


@router.post("/api/folders/create")
def api_create_folder(request: Request, base_folder: str = Form(...), new_folder_name: str = Form(...)):
    if not auth.is_authenticated(request):
        raise HTTPException(status_code=401, detail="Unauthorized")

    base_path = Path(base_folder)
    if not auth._is_safe_lesson_path(base_path):
        raise HTTPException(status_code=403, detail="Forbidden: base folder is outside allowed directories")

    clean_name = new_folder_name.strip()
    if not clean_name:
        return JSONResponse({"status": "error", "message": "Folder name cannot be empty"}, status_code=400)
    if clean_name in (".", "..") or "/" in clean_name or "\\" in clean_name:
        raise HTTPException(status_code=403, detail="Forbidden: invalid folder path")

    candidate_path = base_path / clean_name
    if not auth._is_safe_lesson_path(candidate_path):
        raise HTTPException(status_code=403, detail="Forbidden: target folder is outside allowed directories")

    try:
        new_path = storage.create_new_folder(base_folder, clean_name)
        if hasattr(storage, "FOLDER_CACHE"):
            storage.FOLDER_CACHE.clear()
        if hasattr(storage, "_ALL_FOLDERS_CACHE"):
            storage._ALL_FOLDERS_CACHE = None
        return JSONResponse({"status": "success", "new_folder_path": new_path})
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))
    except Exception as e:
        return JSONResponse({"status": "error", "message": str(e)}, status_code=400)


# ==========================================
# Lesson Classify, Notes, Edit & Delete
# ==========================================


@router.post("/api/lessons/classify")
def classify_lesson(
    request: Request,
    filename: str = Form(...),
    rabbi_name: str = Form(...),
    lesson_topic: Optional[str] = Form(""),
    hebrew_date: str = Form(...),
    destination_folder: str = Form(...),
    source_path: Optional[str] = Form(None),
):
    if not auth.is_authenticated(request):
        raise HTTPException(status_code=401, detail="Unauthorized")

    file_path = locator.locate_lesson_file(source_path or filename, original_path=source_path)
    if not file_path or not file_path.exists():
        raise HTTPException(status_code=404, detail="Source file not found")

    source_file = file_path
    if not auth._is_safe_lesson_path(source_file):
        raise HTTPException(status_code=403, detail="Forbidden: source file path is outside allowed directories")

    dest_dir = Path(destination_folder)
    if not auth._is_safe_lesson_path(dest_dir):
        raise HTTPException(status_code=403, detail="Forbidden: destination folder is outside allowed directories")

    if not dest_dir.exists():
        dest_dir.mkdir(parents=True, exist_ok=True)

    ext = source_file.suffix.lower()
    clean_rabbi = rabbi_name.strip().replace("/", "-").replace("\\", "-")
    clean_topic = (lesson_topic or "").strip().replace("/", "-").replace("\\", "-")
    clean_date = hebrew_date.strip().replace("/", "-").replace("\\", "-")

    if clean_topic:
        final_filename = f"{clean_rabbi}_{clean_topic} ({clean_date}){ext}"
    else:
        final_filename = f"{clean_rabbi} ({clean_date}){ext}"

    unique_dest_path = get_unique_filepath(dest_dir, final_filename)
    if not auth._is_safe_lesson_path(unique_dest_path):
        raise HTTPException(status_code=403, detail="Forbidden: target file path is outside allowed directories")

    # 1. Apply ID3 tags in-place
    metadata = {
        "rabbi": clean_rabbi,
        "topic": clean_topic,
        "status": "classified",
    }
    try:
        apply_id3_tags(source_file, metadata, clean_date)
    except Exception as e:
        print(f"[Classify] ID3 tagging skipped: {e}")

    # 2. Safe move (atomic os.replace on same FS, or size-verified staged copy on cross-FS)
    safe_move(str(source_file), unique_dest_path)

    # 3. Mark notes as resolved
    for note in storage.get_notes_for_file(filename):
        storage.update_note_status(note["id"], "resolved")

    if hasattr(storage, "remove_recorder_source"):
        storage.remove_recorder_source(filename)
    invalidate_pending_lessons_cache()
    if hasattr(storage, "invalidate_notes_cache"):
        storage.invalidate_notes_cache()
    if hasattr(storage, "FOLDER_CACHE"):
        storage.FOLDER_CACHE.clear()

    return JSONResponse({
        "status": "success",
        "final_path": str(unique_dest_path),
        "filename": unique_dest_path.name,
    })


@router.get("/api/notes/all")
def get_all_notes(request: Request):
    if not auth.is_authenticated(request):
        raise HTTPException(status_code=401, detail="Unauthorized")

    notes = storage.get_notes_data()
    return JSONResponse({"status": "success", "notes": notes})


@router.post("/api/notes/status")
def change_note_status(request: Request, note_id: int = Form(...), status: str = Form(...)):
    if not auth.is_authenticated(request):
        raise HTTPException(status_code=401, detail="Unauthorized")

    success = storage.update_note_status(note_id, status)
    return JSONResponse({"status": "success" if success else "error"})


@router.get("/api/lessons/details_for_edit")
def get_lesson_details_for_edit(
    request: Request,
    filename: str = Query(...),
    note_id: Optional[str] = Query(None),
    original_path: Optional[str] = Query(None),
    folder_path: Optional[str] = Query(None),
):
    if not auth.is_authenticated(request):
        raise HTTPException(status_code=401, detail="Unauthorized")

    clean_note_id: Optional[int] = None
    if note_id and str(note_id).strip():
        try:
            clean_note_id = int(str(note_id).strip())
        except (ValueError, TypeError):
            clean_note_id = None

    # Auto-fetch original_path from note if not provided in query
    if not original_path and clean_note_id:
        try:
            for n in storage.get_notes_data():
                if n.get("id") == clean_note_id and n.get("original_path"):
                    original_path = n.get("original_path")
                    break
        except Exception:
            pass

    file_path = locator.locate_lesson_file(filename, original_path=original_path, folder_path=folder_path)
    if not file_path or not file_path.exists():
        return JSONResponse({"status": "success", "found": False})

    name_no_ext = file_path.stem
    rabbi = ""
    topic = ""
    hebrew_date = ""

    # Try parsing date in parentheses: (יב אלול תשפו)
    date_match = re.search(r"\(([^)]+)\)$", name_no_ext)
    if date_match:
        hebrew_date = date_match.group(1).replace("_", " ")
        name_no_ext = name_no_ext[:date_match.start()].rstrip("_ ")

    parts = name_no_ext.split("_")
    if len(parts) >= 2:
        rabbi = parts[0].strip()
        topic = "_".join(parts[1:]).strip()
    elif len(parts) == 1:
        rabbi = parts[0].strip()

    # Clean leading track numbers from rabbi name (e.g. '01הרב אלישיב' -> 'הרב אלישיב')
    clean_rabbi = re.sub(r"^\d+[\s_.\-]*", "", rabbi)
    if clean_rabbi:
        rabbi = clean_rabbi

    if not hebrew_date:
        file_dt = extract_recording_datetime(file_path)
        hebrew_date = get_hebrew_date_str(file_dt)

    root_str = str(config.NETWORK_MOUNT_POINT if config.NETWORK_MOUNT_POINT.exists() else config.LOCAL_STAGING_DIR)
    try:
        rel_folder = os.path.relpath(str(file_path.parent), root_str)
        if rel_folder == ".":
            rel_folder = "ראשי (שרת הישיבה)"
    except Exception:
        rel_folder = str(file_path.parent)

    return JSONResponse({
        "status": "success",
        "found": True,
        "filename": file_path.name,
        "full_path": str(file_path),
        "parent_folder": str(file_path.parent),
        "parent_folder_rel": rel_folder,
        "rabbi": rabbi,
        "topic": topic,
        "hebrew_date": hebrew_date,
    })


@router.post("/api/lessons/update")
def update_lesson(
    request: Request,
    source_path: str = Form(...),
    rabbi_name: str = Form(...),
    lesson_topic: Optional[str] = Form(""),
    hebrew_date: str = Form(...),
    destination_folder: str = Form(...),
    note_id: Optional[str] = Form(None),
):
    if not auth.is_authenticated(request):
        raise HTTPException(status_code=401, detail="Unauthorized")

    clean_note_id: Optional[int] = None
    if note_id and str(note_id).strip():
        try:
            clean_note_id = int(str(note_id).strip())
        except (ValueError, TypeError):
            clean_note_id = None

    source_file = Path(source_path)
    if not source_file.exists() or not source_file.is_file():
        resolved_src = locator.locate_lesson_file(source_path, original_path=source_path)
        if resolved_src and resolved_src.is_file():
            source_file = resolved_src
        else:
            raise HTTPException(status_code=404, detail="Source file not found")
    if not auth._is_safe_lesson_path(source_file):
        raise HTTPException(status_code=403, detail="Forbidden: file path is outside allowed directories")

    dest_dir = Path(destination_folder)
    if not auth._is_safe_lesson_path(dest_dir):
        raise HTTPException(status_code=403, detail="Forbidden: destination folder is outside allowed directories")
    dest_dir.mkdir(parents=True, exist_ok=True)

    ext = source_file.suffix.lower()
    clean_rabbi = rabbi_name.strip().replace("/", "-").replace("\\", "-")
    clean_topic = (lesson_topic or "").strip().replace("/", "-").replace("\\", "-")
    clean_date = hebrew_date.strip().replace("/", "-").replace("\\", "-")

    if clean_topic:
        final_filename = f"{clean_rabbi}_{clean_topic} ({clean_date}){ext}"
    else:
        final_filename = f"{clean_rabbi} ({clean_date}){ext}"

    unique_dest_path = get_unique_filepath(dest_dir, final_filename)
    if not auth._is_safe_lesson_path(unique_dest_path):
        raise HTTPException(status_code=403, detail="Forbidden: target file path is outside allowed directories")

    # 1. Update ID3 tags
    metadata = {
        "rabbi": clean_rabbi,
        "topic": clean_topic,
        "status": "classified",
    }
    try:
        apply_id3_tags(source_file, metadata, clean_date)
    except Exception as e:
        print(f"[Update Lesson] ID3 tagging skipped: {e}")

    # 2. Safe Rename / Move
    safe_move(str(source_file), unique_dest_path)

    # 3. Mark note as resolved if provided
    if clean_note_id is not None:
        storage.update_note_status(clean_note_id, "resolved")
    elif note_id and str(note_id).strip():
        storage.update_note_status(str(note_id).strip(), "resolved")

    # Also resolve notes for old source file name
    for note in storage.get_notes_for_file(source_file.name):
        storage.update_note_status(note["id"], "resolved")

    invalidate_pending_lessons_cache()
    if hasattr(storage, "invalidate_notes_cache"):
        storage.invalidate_notes_cache()
    if hasattr(storage, "FOLDER_CACHE"):
        storage.FOLDER_CACHE.clear()

    return JSONResponse({
        "status": "success",
        "final_path": str(unique_dest_path),
        "filename": unique_dest_path.name,
    })


@router.post("/api/lessons/delete")
def delete_lesson(
    request: Request,
    filename: str = Form(...),
    source_path: Optional[str] = Form(None),
):
    if not auth.is_authenticated(request):
        raise HTTPException(status_code=401, detail="Unauthorized")

    file_path = locator.locate_lesson_file(source_path or filename, original_path=source_path)
    if not file_path or not file_path.exists() or not file_path.is_file():
        raise HTTPException(status_code=404, detail="File not found")
    if not auth._is_safe_lesson_path(file_path):
        raise HTTPException(status_code=403, detail="Forbidden: file path is outside allowed directories")

    try:
        parent_dir = file_path.parent
        clean_fn = file_path.name
        file_path.unlink()

        # Clean any CIFS temporary files in parent dir
        try:
            for f in parent_dir.iterdir():
                if f.is_file() and ("smb" in f.name.lower()):
                    try:
                        f.unlink(missing_ok=True)
                    except Exception:
                        pass
        except Exception:
            pass

        # Resolve any open notes for this file
        for note in storage.get_notes_for_file(clean_fn):
            storage.update_note_status(note["id"], "resolved")

        if hasattr(storage, "remove_recorder_source"):
            storage.remove_recorder_source(clean_fn)
        invalidate_pending_lessons_cache()
        if hasattr(storage, "invalidate_notes_cache"):
            storage.invalidate_notes_cache()
        if hasattr(storage, "FOLDER_CACHE"):
            storage.FOLDER_CACHE.clear()

        return JSONResponse({"status": "success", "message": "הקובץ נמחק בהצלחה"})
    except Exception as e:
        return JSONResponse({"status": "error", "message": str(e)}, status_code=500)


# ==========================================
# Protected Admin Debug Endpoint
# ==========================================


@router.get("/api/debug/upload-status")
def debug_upload_status(request: Request):
    if not auth.is_authenticated(request):
        raise HTTPException(status_code=401, detail="Unauthorized")

    proc_mounts = Path("/proc/mounts").read_text(errors="ignore") if Path("/proc/mounts").exists() else ""
    fstab_content = Path("/etc/fstab").read_text(errors="ignore") if Path("/etc/fstab").exists() else ""
    upload_mount = config.NETWORK_UPLOAD_MOUNT

    upload_files = []
    if upload_mount.exists():
        try:
            upload_files = [p.name for p in upload_mount.iterdir()]
        except Exception as e:
            upload_files = [f"Error reading dir: {e}"]

    primary_upload_files = []
    if config.NETWORK_SHARE_UPLOAD_SUBDIR.exists():
        try:
            primary_upload_files = [p.name for p in config.NETWORK_SHARE_UPLOAD_SUBDIR.iterdir()]
        except Exception as e:
            primary_upload_files = [f"Error reading dir: {e}"]

    return {
        "status": "success",
        "upload_mount": str(upload_mount),
        "upload_mount_exists": upload_mount.exists(),
        "upload_mount_is_mounted": config.is_path_mounted(upload_mount),
        "upload_mount_files_count": len(upload_files),
        "upload_mount_sample_files": upload_files[:15],
        "primary_share_mounted": config.is_network_share_mounted(),
        "primary_share_upload_subdir": str(config.NETWORK_SHARE_UPLOAD_SUBDIR),
        "primary_share_upload_subdir_exists": config.NETWORK_SHARE_UPLOAD_SUBDIR.exists(),
        "primary_share_upload_subdir_sample_files": primary_upload_files[:15],
        "resolved_upload_dirs": [str(d) for d in config.get_upload_dirs()],
        "cifs_mounts": [line.strip() for line in proc_mounts.splitlines() if "cifs" in line.lower() or "smb" in line.lower()],
        "fstab_upload_lines": [line.strip() for line in fstab_content.splitlines() if "upload" in line.lower() or "העלאת" in line],
    }
