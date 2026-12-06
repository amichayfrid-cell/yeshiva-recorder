import os
import re
import time
import shutil
import hashlib
import threading
import subprocess
import mimetypes
import zipfile
import html
import xml.etree.ElementTree as ET
from urllib.parse import quote, unquote
from pathlib import Path
import secrets
from datetime import datetime, timedelta
import unicodedata
from typing import Optional, List, Dict, Any, Tuple, Union, Set

from fastapi import FastAPI, Request, Form, Depends, HTTPException, status, Query
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse, RedirectResponse, FileResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel

import config
from core.hebrew_date import (
    get_hebrew_date_str, 
    extract_recording_datetime, 
    extract_hebrew_date_from_filename
)
from core.file_manager import apply_id3_tags, get_unique_filepath
from web import storage

app = FastAPI(title="מערכת מיון שיעורי הישיבה", version="2.0.0")

try:
    from starlette.middleware.gzip import GZipMiddleware
    from starlette.types import ASGIApp, Receive, Scope, Send

    class SafeGZipMiddleware:
        """
        GZip compression middleware that exempts audio/video streaming endpoints.
        Audio files (MP3, WAV, AAC, M4A) are already compressed; compressing them
        breaks HTML5 <audio> Range requests and causes playback decode failures.
        """
        def __init__(self, app: ASGIApp, minimum_size: int = 1000):
            self.app = app
            self.gzip_middleware = GZipMiddleware(app, minimum_size=minimum_size)

        async def __call__(self, scope: Scope, receive: Receive, send: Send):
            if scope["type"] == "http":
                path = scope.get("path", "")
                if path.startswith("/api/audio"):
                    # Pass through raw uncompressed audio bytes directly
                    await self.app(scope, receive, send)
                    return
            await self.gzip_middleware(scope, receive, send)

    app.add_middleware(SafeGZipMiddleware, minimum_size=1000)
except Exception as e:
    print(f"SafeGZipMiddleware init skipped: {e}")

@app.middleware("http")
async def add_performance_cache_headers(request: Request, call_next):
    response = await call_next(request)
    if request.url.path.startswith("/static/"):
        if "cache-control" not in response.headers:
            response.headers["Cache-Control"] = "public, max-age=86400"
    return response

BASE_WEB_DIR = Path(__file__).resolve().parent
TEMPLATES_DIR = BASE_WEB_DIR / "templates"
STATIC_DIR = BASE_WEB_DIR / "static"

app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
templates = Jinja2Templates(directory=str(TEMPLATES_DIR))

ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "Audio8")
COOKIE_NAME = "yeshiva_session"
ACTIVE_SESSIONS: Set[str] = set()

def is_authenticated(request: Request) -> bool:
    token = request.cookies.get(COOKIE_NAME)
    return bool(token and token in ACTIVE_SESSIONS)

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

def _is_safe_lesson_path(file_path: Path) -> bool:
    """Validates that file_path is contained within config.DATA_DIR, config.NETWORK_MOUNT_POINT, or config.NETWORK_UPLOAD_MOUNT."""
    allowed_roots = [
        config.DATA_DIR,
        config.NETWORK_MOUNT_POINT,
        getattr(config, "NETWORK_UPLOAD_MOUNT", None),
    ]
    try:
        resolved_file = file_path.resolve()
    except OSError:
        return False
    for root in allowed_roots:
        if root is None:
            continue
        try:
            if resolved_file.is_relative_to(root.resolve()):
                return True
        except Exception:
            pass
    return False

TRANSCODED_CACHE_DIR = config.DATA_DIR / "transcoded_cache"
TRANSCODED_CACHE_DIR.mkdir(parents=True, exist_ok=True)

class TranscodeJob:
    def __init__(self, cache_key: str, src_path: Path, cached_mp3: Path, temp_mp3: Path):
        self.cache_key = cache_key
        self.src_path = src_path
        self.cached_mp3 = cached_mp3
        self.temp_mp3 = temp_mp3
        self.done_event = threading.Event()
        self.success = False
        self.error: Optional[str] = None
        self.thread: Optional[threading.Thread] = None

_TRANSCODE_JOBS_LOCK = threading.Lock()
_ACTIVE_TRANSCODE_JOBS: Dict[str, TranscodeJob] = {}

def prune_transcode_cache(max_size_bytes: int = 10 * 1024 * 1024 * 1024):
    """Keeps the transcoded audio cache under max_size_bytes (default 10GB)."""
    try:
        if not TRANSCODED_CACHE_DIR.exists():
            return
        files = list(TRANSCODED_CACHE_DIR.glob("*.mp3"))
        total_size = sum(f.stat().st_size for f in files)
        if total_size > max_size_bytes:
            files.sort(key=lambda f: f.stat().st_mtime)
            for f in files:
                try:
                    f_size = f.stat().st_size
                    f.unlink(missing_ok=True)
                    total_size -= f_size
                    if total_size <= max_size_bytes * 0.75:
                        break
                except Exception:
                    pass
    except Exception as e:
        print(f"[Cache Pruning Error]: {e}")

def _run_ffmpeg_transcode_job(job: TranscodeJob):
    """
    Worker that transcodes WMA/WAV to high-quality 192k MP3 with FFmpeg.
    Uses explicit -f mp3 format and .mp3 extension so FFmpeg never fails muxer detection.
    """
    ffmpeg_bin = shutil.which("ffmpeg")
    if not ffmpeg_bin:
        print("[Transcode Error] FFmpeg binary not found on server!")
        job.error = "FFmpeg not installed"
        job.done_event.set()
        with _TRANSCODE_JOBS_LOCK:
            _ACTIVE_TRANSCODE_JOBS.pop(job.cache_key, None)
        return

    # Stage 1: High-fidelity (192k), fast multi-threaded transcode
    cmd1 = [
        ffmpeg_bin,
        "-y",
        "-threads", "0",
        "-fflags", "+genpts+discardcorrupt",
        "-err_detect", "ignore_err",
        "-avoid_negative_ts", "make_zero",
        "-i", str(job.src_path),
        "-map", "0:a:0?",
        "-vn",
        "-c:a", "libmp3lame",
        "-b:a", "192k",
        "-ar", "44100",
        "-f", "mp3",
        str(job.temp_mp3)
    ]

    try:
        proc = subprocess.run(cmd1, capture_output=True, timeout=180)
        if proc.returncode == 0 and job.temp_mp3.exists() and job.temp_mp3.stat().st_size > 1000:
            job.temp_mp3.replace(job.cached_mp3)
            job.success = True
            print(f"[Transcode Success] {job.src_path.name} -> {job.cached_mp3.name} ({round(job.cached_mp3.stat().st_size / 1024 / 1024, 2)} MB)")
            prune_transcode_cache()
            return
        else:
            err_msg = proc.stderr.decode("utf-8", errors="replace") if proc.stderr else "unknown"
            print(f"[Transcode Attempt 1 Failed] {job.src_path.name} (exit {proc.returncode}): {err_msg[-300:]}")

            # Stage 2: Resilient fallback for voice/corrupted ASF streams
            cmd2 = [
                ffmpeg_bin,
                "-y",
                "-fflags", "+genpts+discardcorrupt+nobuffer",
                "-err_detect", "ignore_err",
                "-avoid_negative_ts", "make_zero",
                "-i", str(job.src_path),
                "-map", "0:a?",
                "-vn",
                "-c:a", "libmp3lame",
                "-q:a", "3",
                "-ar", "44100",
                "-f", "mp3",
                str(job.temp_mp3)
            ]
            proc2 = subprocess.run(cmd2, capture_output=True, timeout=180)
            if proc2.returncode == 0 and job.temp_mp3.exists() and job.temp_mp3.stat().st_size > 1000:
                job.temp_mp3.replace(job.cached_mp3)
                job.success = True
                print(f"[Transcode Success Stage 2] {job.src_path.name} -> {job.cached_mp3.name}")
                prune_transcode_cache()
                return
            else:
                job.error = "FFmpeg transcode failed"
    except Exception as e:
        job.error = str(e)
        print(f"[Transcode Worker Exception] {job.src_path.name}: {e}")
    finally:
        if job.temp_mp3.exists() and not job.cached_mp3.exists():
            try:
                job.temp_mp3.unlink(missing_ok=True)
            except Exception:
                pass
        job.done_event.set()
        with _TRANSCODE_JOBS_LOCK:
            _ACTIVE_TRANSCODE_JOBS.pop(job.cache_key, None)

def get_or_start_transcode_job(file_path: Path) -> Tuple[Optional[Path], Optional[TranscodeJob]]:
    """Returns (cached_mp3_path, job). If already cached, returns (cached_path, None)."""
    try:
        st = file_path.stat()
        # Stable CIFS/SMB cache key based on file name and exact byte size
        cache_key = hashlib.sha256(f"{file_path.name}_{int(st.st_size)}".encode()).hexdigest()[:24]
    except Exception:
        cache_key = hashlib.sha256(str(file_path.name).encode()).hexdigest()[:24]

    cached_mp3 = TRANSCODED_CACHE_DIR / f"{cache_key}.mp3"
    if cached_mp3.exists() and cached_mp3.stat().st_size > 1000:
        return cached_mp3, None

    with _TRANSCODE_JOBS_LOCK:
        if cached_mp3.exists() and cached_mp3.stat().st_size > 1000:
            return cached_mp3, None

        job = _ACTIVE_TRANSCODE_JOBS.get(cache_key)
        if job is None:
            temp_mp3 = TRANSCODED_CACHE_DIR / f"{cache_key}_tmp_{secrets.token_hex(4)}.mp3"
            job = TranscodeJob(cache_key, file_path, cached_mp3, temp_mp3)
            _ACTIVE_TRANSCODE_JOBS[cache_key] = job
            t = threading.Thread(target=_run_ffmpeg_transcode_job, args=(job,), daemon=True)
            job.thread = t
            t.start()

    return None, job

def serve_static_audio_range(file_path: Path, mime_type: str, request: Optional[Request] = None):
    """
    Serves static audio files with full HTTP 206 Partial Content Range support and streaming generator.
    """
    try:
        file_size = file_path.stat().st_size
    except OSError:
        raise HTTPException(status_code=404, detail="Audio file not accessible")

    range_header = request.headers.get("range") if request else None

    if not range_header:
        headers = {
            "Accept-Ranges": "bytes",
            "Content-Length": str(file_size),
            "Content-Type": mime_type,
            "Content-Encoding": "identity",
            "Cache-Control": "private, max-age=86400",
            "Content-Disposition": f'inline; filename="{file_path.name}"'
        }
        if file_size <= 8 * 1024 * 1024:
            with open(file_path, "rb") as f:
                data = f.read()
            return Response(content=data, status_code=200, headers=headers)
        return FileResponse(path=file_path, media_type=mime_type, filename=file_path.name, headers=headers)

    try:
        byte_range = range_header.replace("bytes=", "").split("-")
        start = int(byte_range[0])
        if byte_range[1] and byte_range[1].strip():
            end = int(byte_range[1])
        else:
            end = file_size - 1

        end = min(end, file_size - 1)
        if start > end or start >= file_size:
            headers = {"Content-Range": f"bytes */{file_size}"}
            raise HTTPException(status_code=416, detail="Requested range not satisfiable", headers=headers)

        length = end - start + 1

        headers = {
            "Content-Range": f"bytes {start}-{end}/{file_size}",
            "Accept-Ranges": "bytes",
            "Content-Length": str(length),
            "Content-Type": mime_type,
            "Content-Encoding": "identity",
            "Cache-Control": "private, max-age=86400"
        }

        # For slices <= 8MB (covers initial HTML5 player probes and normal chunks),
        # return direct raw byte Response so browsers receive exact Content-Length without chunked encoding,
        # ensuring audio.duration is accurately detected by Chrome/Safari/Edge.
        if length <= 8 * 1024 * 1024:
            with open(file_path, "rb") as f:
                f.seek(start)
                data = f.read(length)
            return Response(content=data, status_code=206, headers=headers)

        def iter_range():
            with open(file_path, "rb") as f:
                f.seek(start)
                remaining = length
                chunk_size = 128 * 1024
                while remaining > 0:
                    read_size = min(chunk_size, remaining)
                    data = f.read(read_size)
                    if not data:
                        break
                    remaining -= len(data)
                    yield data

        return StreamingResponse(iter_range(), status_code=206, headers=headers)
    except HTTPException:
        raise
    except Exception as e:
        print(f"[serve_static_audio_range error] {file_path.name}: {e}")
        return FileResponse(path=file_path, media_type=mime_type, filename=file_path.name)

def stream_transcoded_mp3(file_path: Path, request: Optional[Request] = None):
    """
    Transcodes non-MP3 files (WMA, WAV) to seekable, high-quality 192k MP3.
    Caches the result so any subsequent request or seek is 0ms instant.
    """
    cached_mp3, job = get_or_start_transcode_job(file_path)
    if cached_mp3:
        return serve_static_audio_range(cached_mp3, "audio/mpeg", request)

    # Wait for the transcode worker to complete
    job.done_event.wait(timeout=180)

    if job.cached_mp3.exists() and job.cached_mp3.stat().st_size > 1000:
        return serve_static_audio_range(job.cached_mp3, "audio/mpeg", request)

    # Fallback to direct file serve if transcoding failed
    ext = file_path.suffix.lower()
    fallback_mime = "audio/wav" if ext == ".wav" else "audio/x-ms-wma"
    return serve_static_audio_range(file_path, fallback_mime, request)

def stream_audio_file(file_path: Path, request: Optional[Request] = None):
    """
    Unified audio streaming engine for all application endpoints.
    - MP3, M4A, MP4, AAC, OGG: Streamed directly in native format with 0ms delay and full seeking.
    - WMA, WAV: High-quality transcode to 192k MP3 with permanent 0ms persistent caching.
    """
    ext = file_path.suffix.lower()

    if ext in (".mp3", ".wav", ".m4a", ".mp4", ".aac", ".ogg", ".webm", ".mkv", ".mov"):
        mime_map = {
            ".mp3": "audio/mpeg",
            ".wav": "audio/wav",
            ".m4a": "audio/mp4",
            ".mp4": "video/mp4",
            ".webm": "video/webm",
            ".mkv": "video/x-matroska",
            ".mov": "video/quicktime",
            ".aac": "audio/aac",
            ".ogg": "audio/ogg",
        }
        mime_type = mime_map.get(ext, "video/mp4" if ext in (".mp4", ".webm", ".mkv", ".mov") else "audio/mpeg")
        return serve_static_audio_range(file_path, mime_type, request)

    # Browser-incompatible audio formats (AMR, WMA, AIFF, MP2, FLAC, etc.) -> transcode on-the-fly to MP3
    if ext in (".amr", ".wma", ".aif", ".aiff", ".mp2", ".m4b", ".flac", ".opus") or ext in config.USB_AUDIO_EXTENSIONS:
        return stream_transcoded_mp3(file_path, request)

    mime, _ = mimetypes.guess_type(str(file_path))
    return serve_static_audio_range(file_path, mime or "video/mp4" if ext in (".mp4", ".webm", ".mkv", ".mov") else (mime or "audio/mpeg"), request)

# --- Routes ---

@app.get("/", response_class=HTMLResponse)
def index():
    return RedirectResponse(url="/admin")

@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request, error: Optional[str] = None):
    return templates.TemplateResponse(
        request=request,
        name="login.html",
        context={"error": error}
    )

@app.post("/login")
def process_login(password: str = Form(...)):
    if secrets.compare_digest(password, ADMIN_PASSWORD):
        session_token = secrets.token_urlsafe(32)
        ACTIVE_SESSIONS.add(session_token)
        response = RedirectResponse(url="/admin", status_code=status.HTTP_302_FOUND)
        # Session cookie: deleted when browser is closed
        response.set_cookie(key=COOKIE_NAME, value=session_token, httponly=True, samesite="lax")
        return response
    return RedirectResponse(url="/login?error=1", status_code=status.HTTP_302_FOUND)

@app.get("/logout")
def logout(request: Request):
    token = request.cookies.get(COOKIE_NAME)
    if token:
        ACTIVE_SESSIONS.discard(token)
    response = RedirectResponse(url="/login", status_code=status.HTTP_302_FOUND)
    response.delete_cookie(key=COOKIE_NAME)
    response.delete_cookie(key="yeshiva_admin_auth")
    return response

@app.get("/admin", response_class=HTMLResponse)
def admin_dashboard(request: Request):
    if not is_authenticated(request):
        return RedirectResponse(url="/login")
    return templates.TemplateResponse(
        request=request,
        name="admin.html",
        context={}
    )

@app.get("/student", response_class=HTMLResponse)
def student_feedback_page(request: Request, file: Optional[str] = None):
    # Fix backslashes for Linux basename extraction
    clean_file = file.replace('\\', '/') if file else ""
    filename = os.path.basename(clean_file) if clean_file else ""
    return templates.TemplateResponse(
        request=request,
        name="student.html",
        context={
            "original_file": file or "",
            "filename": filename
        }
    )

@app.post("/api/student/notes")
def submit_student_note(
    filename: str = Form(...),
    original_path: str = Form(""),
    description: str = Form(...),
    student_name: Optional[str] = Form(None)
):
    note = storage.save_note(
        filename=filename,
        original_path=original_path,
        note_type="הערה",
        description=description,
        student_name=student_name
    )
    return JSONResponse({"status": "success", "note": note})

_PENDING_LESSONS_CACHE: Optional[Dict[str, Any]] = None
_PENDING_LESSONS_CACHE_TIME: float = 0.0
_PENDING_CACHE_TTL: float = 8.0
_FILE_LOCATION_CACHE: Dict[str, Path] = {}

def invalidate_pending_lessons_cache():
    global _PENDING_LESSONS_CACHE
    _PENDING_LESSONS_CACHE = None
    try:
        _FILE_LOCATION_CACHE.clear()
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

@app.get("/api/lessons/pending")
def list_pending_lessons(request: Request):
    if not is_authenticated(request):
        raise HTTPException(status_code=401, detail="Unauthorized")

    global _PENDING_LESSONS_CACHE, _PENDING_LESSONS_CACHE_TIME
    now_ts = time.time()
    if _PENDING_LESSONS_CACHE is not None and (now_ts - _PENDING_LESSONS_CACHE_TIME) < _PENDING_CACHE_TTL:
        return JSONResponse(_PENDING_LESSONS_CACHE)

    lessons = []
    storage.apply_default_recorder_fixes()
    existing_sources = storage.get_recorder_sources()

    # Target 1: USB Ingestion / needs_review directory
    sorting_dir = get_sorting_dir()
    scan_sources = [
        (sorting_dir, "recorder", "מקלט 1", "badge-source-recorder")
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
                    (u_dir, "upload", "העלאת שיעורים", "badge-source-upload")
                )
        except Exception:
            continue

    # Pre-index student notes once for O(1) in-memory lookup
    open_notes = [n for n in storage.get_notes_data() if n.get("status") == "open"]
    notes_by_filename = {}
    for n in open_notes:
        fn_clean = os.path.basename(n.get("filename", "").replace('\\', '/'))
        notes_by_filename.setdefault(fn_clean, []).append(n)

    for target_dir, source_key, source_label, source_badge_class in scan_sources:
        if not target_dir.exists():
            continue
        entries = _fast_scan_dir_audio(target_dir, recursive=True, max_depth=2)

        for f, st in entries:
            try:
                # Extract true recording datetime (from internal metadata, filename patterns, or preserved stat)
                file_dt = extract_recording_datetime(f, stat_obj=st)
                correct_heb = get_hebrew_date_str(file_dt, check_sunset=False)
                
                curr_fn = f.name
                curr_path = f
                if source_key == "recorder":
                    # Fix any filenames with obsolete sunset-shifted Hebrew dates
                    m_prefix = re.match(r'^\(([^)]+)\)\s*(.+)$', f.name)
                    if m_prefix:
                        old_heb = m_prefix.group(1).strip()
                        rest_name = m_prefix.group(2).strip()
                        if old_heb != correct_heb and any(h_month in old_heb for h_month in ["תשרי", "חשון", "חשוון", "כסלו", "טבת", "שבט", "אדר", "ניסן", "אייר", "סיון", "סיוון", "תמוז", "אב", "אלול"]):
                            new_name = f"({correct_heb}) {rest_name}"
                            new_path = f.parent / new_name
                            try:
                                os.replace(str(f), str(new_path))
                                os.utime(str(new_path), (st.st_atime, st.st_mtime))
                                rec_source = storage.get_recorder_source(f.name)
                                if rec_source:
                                    storage.set_recorder_source(new_name, rec_source)
                                curr_fn = new_name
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
                    is_subfolder = (curr_path.parent.resolve() != target_dir.resolve())
                    if is_subfolder:
                        sub_name = curr_path.parent.name
                        resolved_sub = storage.resolve_recorder_folder_label(sub_name)
                        custom_label = resolved_sub
                        if resolved_sub != sub_name:
                            try:
                                rec_sub_dir = target_dir / resolved_sub
                                rec_sub_dir.mkdir(parents=True, exist_ok=True)
                                dest_file = rec_sub_dir / curr_fn
                                if curr_path.resolve() != dest_file.resolve():
                                    old_parent = curr_path.parent
                                    os.replace(str(curr_path), str(dest_file))
                                    os.utime(str(dest_file), (st.st_atime, st.st_mtime))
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
                            dest_file = rec_sub_dir / curr_fn
                            if curr_path.resolve() != dest_file.resolve():
                                os.replace(str(curr_path), str(dest_file))
                                os.utime(str(dest_file), (st.st_atime, st.st_mtime))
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
                    "source_badge_class": source_badge_class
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
        "upload_dirs": [str(d) for d in upload_dirs]
    }
    _PENDING_LESSONS_CACHE = result_payload
    _PENDING_LESSONS_CACHE_TIME = now_ts

    return JSONResponse(result_payload)

@app.post("/api/lessons/set_recorder_source")
def set_recorder_source(
    request: Request, 
    filename: Optional[str] = Form(""), 
    recorder_label: str = Form(...),
    update_all: Optional[str] = Form("false"),
    old_label: Optional[str] = Form(None)
):
    if not is_authenticated(request):
        raise HTTPException(status_code=401, detail="Unauthorized")

    clean_fn = os.path.basename((filename or "").replace('\\', '/'))
    clean_label = storage.clean_user_recorder_label(recorder_label)
    if not clean_label:
        clean_label = "מקלט 1"

    sorting_dir = get_sorting_dir()
    is_update_all = str(update_all).lower() in ("true", "1", "yes")

    if is_update_all:
        storage.set_all_recorders_source(old_label or "מקלט שמע", clean_label)
    else:
        if clean_fn:
            storage.set_recorder_source(clean_fn, clean_label)
            try:
                curr_f = locate_lesson_file(clean_fn)
                if curr_f and curr_f.is_file():
                    dest_dir = sorting_dir / clean_label
                    dest_dir.mkdir(parents=True, exist_ok=True)
                    dest_path = dest_dir / curr_f.name
                    if curr_f.resolve() != dest_path.resolve():
                        os.replace(str(curr_f), str(dest_path))
            except Exception:
                pass

    invalidate_pending_lessons_cache()
    return JSONResponse({"status": "success", "filename": clean_fn, "recorder_label": clean_label})

@app.post("/api/lessons/set_hebrew_date")
def set_lesson_hebrew_date(
    request: Request,
    filename: str = Form(...),
    hebrew_date: str = Form(...)
):
    if not is_authenticated(request):
        raise HTTPException(status_code=401, detail="Unauthorized")

    clean_fn = os.path.basename(filename.replace('\\', '/'))
    clean_date = hebrew_date.strip().replace('/', '-')
    if not clean_date:
        raise HTTPException(status_code=400, detail="Hebrew date cannot be empty")

    file_path = locate_lesson_file(clean_fn)
    if not file_path or not file_path.exists():
        raise HTTPException(status_code=404, detail="File not found")
    if not _is_safe_lesson_path(file_path):
        raise HTTPException(status_code=403, detail="Forbidden: file path is outside allowed directories")

    m = re.match(r'^\(([^)]+)\)\s*(.+)$', file_path.name)
    if m:
        new_name = f"({clean_date}) {m.group(2)}"
    else:
        new_name = f"({clean_date}) {file_path.name}"

    new_path = file_path.parent / new_name
    try:
        os.replace(str(file_path), str(new_path))
        rec = storage.get_recorder_source(file_path.name)
        if rec:
            storage.set_recorder_source(new_name, rec)
        invalidate_pending_lessons_cache()
        return JSONResponse({"status": "success", "old_filename": clean_fn, "new_filename": new_name, "hebrew_date": clean_date})
    except Exception as e:
        return JSONResponse({"status": "error", "message": str(e)}, status_code=500)

@app.get("/api/audio/stream")
def stream_audio(request: Request, filename: str = Query(...), source_path: Optional[str] = Query(None)):
    if not is_authenticated(request):
        raise HTTPException(status_code=401, detail="Unauthorized")

    file_path = None
    if source_path:
        p = Path(source_path)
        try:
            if p.is_file():
                file_path = p
        except Exception:
            pass

    if not file_path:
        file_path = locate_lesson_file(source_path or filename, original_path=source_path)

    if not file_path or not file_path.exists() or not file_path.is_file():
        raise HTTPException(status_code=404, detail="File not found")

    return stream_audio_file(file_path, request)

class FolderListRequest(BaseModel):
    path: Optional[str] = None

@app.post("/api/folders/list")
def api_list_folders_post(request: Request, body: FolderListRequest):
    if not is_authenticated(request):
        raise HTTPException(status_code=401, detail="Unauthorized")

    data = storage.list_direct_subfolders(body.path)
    return JSONResponse({"status": "success", **data})

@app.get("/api/folders/search")
def api_search_folders(request: Request, q: str = Query("", description="Folder search query")):
    if not is_authenticated(request):
        raise HTTPException(status_code=401, detail="Unauthorized")

    results = storage.search_folders(q)
    return JSONResponse({"status": "success", "results": results, "query": q})

@app.post("/api/folders/create")
def api_create_folder(request: Request, base_folder: str = Form(...), new_folder_name: str = Form(...)):
    if not is_authenticated(request):
        raise HTTPException(status_code=401, detail="Unauthorized")

    try:
        new_path = storage.create_new_folder(base_folder, new_folder_name)
        if hasattr(storage, "FOLDER_CACHE"):
            storage.FOLDER_CACHE.clear()
        if hasattr(storage, "_ALL_FOLDERS_CACHE"):
            storage._ALL_FOLDERS_CACHE = None
        return JSONResponse({"status": "success", "new_folder_path": new_path})
    except Exception as e:
        return JSONResponse({"status": "error", "message": str(e)}, status_code=400)

@app.post("/api/lessons/classify")
def classify_lesson(
    request: Request,
    filename: str = Form(...),
    rabbi_name: str = Form(...),
    lesson_topic: Optional[str] = Form(""),
    hebrew_date: str = Form(...),
    destination_folder: str = Form(...),
    source_path: Optional[str] = Form(None)
):
    if not is_authenticated(request):
        raise HTTPException(status_code=401, detail="Unauthorized")

    file_path = locate_lesson_file(source_path or filename, original_path=source_path)
    if not file_path or not file_path.exists():
        raise HTTPException(status_code=404, detail="Source file not found")

    source_file = file_path

    dest_dir = Path(destination_folder)
    if not dest_dir.exists():
        dest_dir.mkdir(parents=True, exist_ok=True)

    ext = source_file.suffix.lower()
    clean_rabbi = rabbi_name.strip().replace("/", "-")
    clean_topic = lesson_topic.strip().replace("/", "-")
    clean_date = hebrew_date.strip().replace("/", "-")

    if clean_topic:
        final_filename = f"{clean_rabbi}_{clean_topic} ({clean_date}){ext}"
    else:
        final_filename = f"{clean_rabbi} ({clean_date}){ext}"

    unique_dest_path = get_unique_filepath(dest_dir, final_filename)

    # 1. Apply ID3 tags in-place
    metadata = {
        "rabbi": clean_rabbi,
        "topic": clean_topic,
        "status": "classified"
    }
    try:
        apply_id3_tags(source_file, metadata, clean_date)
    except Exception as e:
        print(f"[Classify] ID3 tagging skipped: {e}")

    # 2. Instant rename/move within same CIFS filesystem (0.05s)
    try:
        shutil.move(str(source_file), str(unique_dest_path))
    except Exception as e:
        # Fallback
        shutil.copy2(str(source_file), str(unique_dest_path))
        source_file.unlink(missing_ok=True)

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
        "filename": unique_dest_path.name
    })

@app.get("/api/notes/all")
def get_all_notes(request: Request):
    if not is_authenticated(request):
        raise HTTPException(status_code=401, detail="Unauthorized")

    notes = storage.get_notes_data()
    return JSONResponse({"status": "success", "notes": notes})

@app.post("/api/notes/status")
def change_note_status(request: Request, note_id: int = Form(...), status: str = Form(...)):
    if not is_authenticated(request):
        raise HTTPException(status_code=401, detail="Unauthorized")

    success = storage.update_note_status(note_id, status)
    return JSONResponse({"status": "success" if success else "error"})

def normalize_hebrew_string(s: str) -> str:
    """
    Normalizes Hebrew strings for robust matching:
    1. Unicode NFC normalization.
    2. Maps all Geresh/apostrophe variants to standard ASCII single quote:
       ' (\u0027), ׳ (\u05f3 Hebrew Geresh), ’ (\u2019), ‘ (\u2018), ` (\u0060) -> '
    3. Maps all Gershayim/quote variants to standard ASCII double quote:
       " (\u0022), ״ (\u05f4 Hebrew Gershayim), ” (\u201d), “ (\u201c), '' (two single quotes) -> "
    4. Strips leading/trailing whitespace.
    """
    if not s:
        return ""
    s = unicodedata.normalize('NFC', str(s))
    s = s.replace('\u05f3', "'").replace('\u2019', "'").replace('\u2018', "'").replace('`', "'")
    s = s.replace('\u05f4', '"').replace('\u201c', '"').replace('\u201d', '"').replace("''", '"')
    return s.strip()

def hebrew_compare_key(s: str) -> str:
    """
    Ultra-aggressive normalization for Hebrew file and folder matching:
    - Strips all quotes (", '', ״, ”)
    - Strips all apostrophes (', ׳, ’, `)
    - Strips all dashes, underscores, spaces, brackets, punctuation
    - Strips common audio extensions (.mp3, .wav, .m4a, .ogg, .wma)
    - Lowers case
    Example:
      "ר' אליאב שניצר (כא אלול פו).mp3" -> "ראליאבשניצרכאאלולפו"
      "ר אליאב שניצר (כא אלול פו).mp3"  -> "ראליאבשניצרכאאלולפו" (Exact match!)
      "שנת התשפ"ז"                      -> "שנתהתשפז"
      "שנת התשפ''ז"                     -> "שנתהתשפז" (Exact match!)
    """
    if not s:
        return ""
    s = unicodedata.normalize('NFC', str(s))
    s = re.sub(r'\.(mp3|wav|m4a|ogg|wma)$', '', s, flags=re.IGNORECASE)
    s = s.replace('\u05f3', '').replace('\u05f4', '')
    s = s.replace("''", '').replace('"', '').replace("'", '').replace('`', '').replace('״', '').replace('׳', '').replace('”', '').replace('“', '')
    s = re.sub(r'[\s_()\-–—.,/\\:;!?[\]{}]+', '', s)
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
    m1 = re.match(r'^(\d+)', k1)
    m2 = re.match(r'^(\d+)', k2)
    if m1 and m2:
        if int(m1.group(1)) != int(m2.group(1)):
            return False
    k1_strip = re.sub(r'^\d+', '', k1)
    k2_strip = re.sub(r'^\d+', '', k2)
    return bool(k1_strip and k1_strip == k2_strip)

def resolve_path_with_fuzzy_hebrew(base_dir: Path, relative_parts: List[str]) -> Optional[Path]:
    """
    Traverses from base_dir through relative_parts segment by segment.
    At each step, if direct match fails, checks children using:
    1. normalize_hebrew_string
    2. hebrew_compare_key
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
        key_part = hebrew_compare_key(part)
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
    candidates = []
    if not path_str:
        return candidates

    try:
        path_str = unquote(path_str)
    except Exception:
        pass

    p_clean = path_str.replace('\\', '/').strip()
    direct_p = Path(p_clean)
    candidates.append(direct_p)

    clean_no_prefix = p_clean
    # Strip Windows drive letters (e.g. Z:/ or D:/)
    clean_no_prefix = re.sub(r'^[a-zA-Z]:[/]?', '', clean_no_prefix)

    # Strip UNC share names (e.g. //mdserver/שיעורי שמע, //192.168.1.244/שיעורי שמע)
    clean_no_prefix = re.sub(r'^//[^/]+/(שיעורי שמע|שיעורי_שמע)[/]?', '', clean_no_prefix)
    clean_no_prefix = re.sub(r'^//[^/]+/(העלאת שיעורים|העלאת_שיעורים)[/]?', '', clean_no_prefix)
    if clean_no_prefix.startswith('//'):
        clean_no_prefix = re.sub(r'^//[^/]+/[^/]+[/]?', '', clean_no_prefix)

    # Strip Linux mount roots if absolute path was passed
    for mnt in ["/mnt/yeshiva_share", "/mnt/yeshiva_upload", "/mnt/needs_review", "/mnt/local_staging"]:
        if clean_no_prefix.startswith(mnt):
            clean_no_prefix = clean_no_prefix[len(mnt):]
            break

    clean_no_prefix = clean_no_prefix.lstrip('/')
    parts = [p for p in clean_no_prefix.split('/') if p]

    root_mounts = [
        storage.get_explorer_root(),
        config.NETWORK_MOUNT_POINT,
        config.LOCAL_STAGING_DIR,
        config.NETWORK_UPLOAD_MOUNT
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
    folder_path: Optional[str] = None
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
    clean_fn = os.path.basename(filename.replace('\\', '/'))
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
                    # Check directory entries with hebrew_keys_match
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
            n_fn = os.path.basename(n.get("filename", "").replace('\\', '/'))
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
        fn_raw_words = [w for w in re.split(r'[\s_()\-"]+', norm_fn) if len(w) >= 2 and not w.endswith('.mp3')]
        fn_clean_words = [re.sub(r'^\d+', '', w) for w in fn_raw_words]
        
        # Stop-words that should not be used as the sole criteria for crawling
        DATE_AND_GENERIC_STOPWORDS = {
            'הרב', 'הרבע', 'שנת', 'שנה', 'שיעורי', 'הישיבה', 'השבוע', 'ארכיון', 'סדר', 'בסדר',
            'תשפ', 'תשפא', 'תשפב', 'תשפג', 'תשפד', 'תשפה', 'תשפו', 'תשפז', 'תשפח', 'תשפט',
            'תשע', 'תשעו', 'תשעז', 'תשעח', 'תשעט',
            'תשרי', 'חשון', 'חשוון', 'כסלו', 'טבת', 'שבט', 'אדר', 'ניסן', 'אייר', 'סיון', 'סיוון', 'תמוז', 'אב', 'אלול'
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
                # Full keyword match
                if kw in fold_name_norm:
                    score += 5
                elif kw in fold_bread_norm:
                    score += 3
                # Stem / prefix match for 3+ letters (e.g. אגרת <-> אגרות)
                elif len(kw) >= 3:
                    stem = kw[:3]
                    if stem in fold_name_norm:
                        score += 3
                    elif stem in fold_bread_norm:
                        score += 1

            if score > 0:
                scored_candidates.append((score, fold))

        # Sort highest score first, and inspect top 25 candidate folders max to prevent CIFS network timeouts (<0.2s)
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
                        # Check files inside top-level directory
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

@app.get("/api/lessons/details_for_edit")
def get_lesson_details_for_edit(
    request: Request, 
    filename: str = Query(...), 
    note_id: Optional[str] = Query(None),
    original_path: Optional[str] = Query(None),
    folder_path: Optional[str] = Query(None)
):
    if not is_authenticated(request):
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

    file_path = locate_lesson_file(filename, original_path=original_path, folder_path=folder_path)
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

    # Clean leading track numbers from rabbi name (e.g. '01הרב אלישיב' -> 'הרב אלישיב', '49הרב דרור' -> 'הרב דרור')
    clean_rabbi = re.sub(r'^\d+[\s_.\-]*', '', rabbi)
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
        "hebrew_date": hebrew_date
    })

@app.post("/api/lessons/update")
def update_lesson(
    request: Request,
    source_path: str = Form(...),
    rabbi_name: str = Form(...),
    lesson_topic: Optional[str] = Form(""),
    hebrew_date: str = Form(...),
    destination_folder: str = Form(...),
    note_id: Optional[str] = Form(None)
):
    if not is_authenticated(request):
        raise HTTPException(status_code=401, detail="Unauthorized")

    clean_note_id: Optional[int] = None
    if note_id and str(note_id).strip():
        try:
            clean_note_id = int(str(note_id).strip())
        except (ValueError, TypeError):
            clean_note_id = None

    source_file = Path(source_path)
    if not source_file.exists() or not source_file.is_file():
        resolved_src = locate_lesson_file(source_path, original_path=source_path)
        if resolved_src and resolved_src.is_file():
            source_file = resolved_src
        else:
            raise HTTPException(status_code=404, detail="Source file not found")
    if not _is_safe_lesson_path(source_file):
        raise HTTPException(status_code=403, detail="Forbidden: file path is outside allowed directories")

    dest_dir = Path(destination_folder)
    dest_dir.mkdir(parents=True, exist_ok=True)

    ext = source_file.suffix.lower()
    clean_rabbi = rabbi_name.strip().replace("/", "-")
    clean_topic = lesson_topic.strip().replace("/", "-") if lesson_topic else ""
    clean_date = hebrew_date.strip().replace("/", "-")

    if clean_topic:
        final_filename = f"{clean_rabbi}_{clean_topic} ({clean_date}){ext}"
    else:
        final_filename = f"{clean_rabbi} ({clean_date}){ext}"

    unique_dest_path = get_unique_filepath(dest_dir, final_filename)

    # 1. Update ID3 tags
    metadata = {
        "rabbi": clean_rabbi,
        "topic": clean_topic,
        "status": "classified"
    }
    try:
        apply_id3_tags(source_file, metadata, clean_date)
    except Exception as e:
        print(f"[Update Lesson] ID3 tagging skipped: {e}")

    # 2. Rename / Move
    try:
        shutil.move(str(source_file), str(unique_dest_path))
    except Exception as e:
        shutil.copy2(str(source_file), str(unique_dest_path))
        source_file.unlink(missing_ok=True)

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
        "filename": unique_dest_path.name
    })

@app.post("/api/lessons/delete")
def delete_lesson(
    request: Request, 
    filename: str = Form(...),
    source_path: Optional[str] = Form(None)
):
    if not is_authenticated(request):
        raise HTTPException(status_code=401, detail="Unauthorized")

    file_path = locate_lesson_file(source_path or filename, original_path=source_path)
    if not file_path or not file_path.exists() or not file_path.is_file():
        raise HTTPException(status_code=404, detail="File not found")
    if not _is_safe_lesson_path(file_path):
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
# Rav Tzvi Protected Streaming Logic
# ==========================================
STREAMING_TOKENS = {}

@app.post("/api/rav-tzvi/token")
def get_stream_token(file: str = Query(..., description="Relative file subpath")):
    import secrets
    from datetime import datetime, timedelta
    token = secrets.token_urlsafe(16)
    # Token valid for 8 hours (prevents drops during long lessons and pauses)
    STREAMING_TOKENS[token] = {"file": file, "expires": datetime.now() + timedelta(hours=8)}
    
    # Cleanup expired tokens older than 8 hours
    now = datetime.now()
    expired = [t for t, data in list(STREAMING_TOKENS.items()) if data["expires"] < now]
    for t in expired:
        STREAMING_TOKENS.pop(t, None)
        
    return {"token": token}

def is_rav_tzvi_name(name: str) -> bool:
    """
    Safely determines if a directory name refers to Rav Tzvi Kostiner.
    Matches: 'הרב צבי קוסטינר', 'הרב צבי', 'מו"ר הרב צבי', 'קוסטינר', 'שיעורי הרב צבי', etc.
    Strictly excludes: 'הרב צבי יהודה' or other rabbis.
    """
    if not name:
        return False
    clean = unicodedata.normalize('NFC', name).strip()
    clean_norm = clean.replace('״', '"').replace("''", '"').replace('׳', "'")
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
        base_mount / "ארכיון שיעורים"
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
            # First priority: "הרב צבי קוסטינר - ניהול בלבד"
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

    # 1. Direct candidates on network share
    for cand_name in ["מפלגת נעם", "מפלגת נועם", "שיעורי מפלגת נעם", "שיעורי מפלגת נועם", "נעם", "נועם"]:
        cand = base_mount / cand_name
        if cand.exists() and cand.is_dir():
            return cand

    # 2. Search all folders in base_mount for "נעם" (excluding Landau and other rabbis)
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

_RAV_TZVI_SOURCES_CACHE = None
_RAV_TZVI_CACHE_TIME = 0.0
RAV_TZVI_CACHE_TTL = 600.0  # Cache sources for 10 minutes to prevent constant SMB share re-scanning

_RAV_TZVI_BROWSE_CACHE: Dict[str, Tuple[float, Dict[str, Any]]] = {}
RAV_TZVI_BROWSE_CACHE_TTL = 5.0

_RAV_TZVI_SEARCH_CACHE: Dict[str, Tuple[float, Dict[str, Any]]] = {}
_RAV_TZVI_CATALOG_CACHE: Optional[List[Dict[str, Any]]] = None
_RAV_TZVI_CATALOG_TIME: float = 0.0
RAV_TZVI_CATALOG_TTL = 900.0

def get_rav_tzvi_sources() -> Dict[str, Dict[str, Any]]:
    """
    Dynamically scans the network share to discover Rav Tzvi's current zman folder
    (e.g., 'אלול התשפ''ו' or 'שנת התשפ''ז'), the Archive folder, and Noam party.
    Cached for 30s to ensure instantaneous responses without hammering the SMB network mount.
    """
    global _RAV_TZVI_SOURCES_CACHE, _RAV_TZVI_CACHE_TIME
    now = time.time()
    if _RAV_TZVI_SOURCES_CACHE is not None and (now - _RAV_TZVI_CACHE_TIME) < RAV_TZVI_CACHE_TTL:
        return _RAV_TZVI_SOURCES_CACHE

    sources = {}
    is_mounted = is_network_share_mounted()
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
        "System Volume Information"
    }

    if is_mounted and base_mount.exists() and base_mount.is_dir():

        # 1. Dynamically scan all semester and year folders in base_mount
        try:
            for item in sorted(base_mount.iterdir(), key=lambda x: x.name, reverse=True):
                if item.is_dir() and not item.name.startswith(".") and item.name not in EXCLUDED and "רבנים שונים" not in item.name and "מפלג" not in item.name and "נעם" not in item.name and "נועם" not in item.name:
                    rt_folder = find_rav_tzvi_in_folder(item)
                    if rt_folder:
                        slug = re.sub(r'[^a-zA-Z0-9_\u0590-\u05FF]', '_', item.name).strip("_")
                        key = f"current_{slug}"
                        sources[key] = {
                            "display_name": f"שיעורים שוטפים ({item.name})",
                            "path": rt_folder
                        }
        except Exception as e:
            print(f"[Rav Tzvi] Error scanning base_mount: {e}")

        # 2. Archive of Rav Tzvi
        arch = find_rav_tzvi_archive(base_mount)
        if arch:
            sources["archive"] = {
                "display_name": "ארכיון שיעורי הרב צבי",
                "path": arch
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
            "path": local_dir
        }

    print(f"[Rav Tzvi] Discovered library sources: {list(sources.keys())}")
    _RAV_TZVI_SOURCES_CACHE = sources
    _RAV_TZVI_CACHE_TIME = now
    return sources

def resolve_rav_tzvi_path(subpath: str = "") -> Tuple[Optional[Path], Optional[str], Optional[Path]]:
    """
    Resolves virtual subpath to an actual filesystem Path.
    Returns: (actual_path, root_key, base_root_path)
    If subpath is empty, returns (None, None, None) which signals the Root View.
    """
    if not subpath or subpath.strip() == "" or subpath == ".":
        return None, None, None

    clean_sub = os.path.normpath(subpath).replace("\\", "/").strip("/")
    parts = clean_sub.split("/")
    root_key = parts[0]
    rel_sub = "/".join(parts[1:])

    sources = get_rav_tzvi_sources()
    if root_key not in sources:
        raise HTTPException(status_code=404, detail="Library section not found")

    base = sources[root_key]["path"]
    if not rel_sub:
        return base, root_key, base

    target = base / rel_sub
    return target, root_key, base

@app.get("/api/rav-tzvi/browse")
def browse_rav_tzvi(subpath: str = Query("", description="Relative folder subpath")):
    """
    Browses Rav Tzvi Kostiner's protected library in an Explorer-like structure.
    Returns breadcrumbs, folders, playable media files, and network connection status.
    """
    sources = get_rav_tzvi_sources()
    target_path, root_key, base_path = resolve_rav_tzvi_path(subpath)
    is_mounted = is_network_share_mounted()
    network_status = {
        "mounted": is_mounted,
        "mount_point": str(config.NETWORK_MOUNT_POINT),
        "sources_count": len([k for k in sources.keys() if k != "local"])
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
                "subfolder_count": subfolder_count
            })
        return {
            "current_subpath": "",
            "breadcrumbs": [{"name": "שיעורי הרב צבי", "subpath": ""}],
            "folders": folders,
            "files": [],
            "total_items": len(folders),
            "network_status": network_status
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
        {"name": root_display, "subpath": root_key}
    ]
    if rel_inside_base:
        parts = rel_inside_base.split("/")
        accumulated = [root_key]
        for part in parts:
            accumulated.append(part)
            breadcrumbs.append({
                "name": part,
                "subpath": "/".join(accumulated)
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
                "subfolder_count": subfolder_count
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
                        "is_image": is_image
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
        "network_status": network_status
    }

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
    catalog = []

    for root_key, info in sources.items():
        base_path = info["path"]
        if not base_path.exists():
            continue
        base_str = str(base_path)
        display_root = info["display_name"]

        try:
            for root, dirs, filenames in os.walk(base_str):
                # Filter out system and hidden directories in-place
                dirs[:] = [d for d in dirs if not d.startswith(".") and d not in ("$RECYCLE.BIN", "System Volume Information", "lost+found")]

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
                        "folder_path": parent_display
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
                            "is_image": is_image
                        })
        except Exception as e:
            print(f"[Rav Tzvi Catalog Error in {root_key}]: {e}")

    _RAV_TZVI_CATALOG_CACHE = catalog
    _RAV_TZVI_CATALOG_TIME = now
    return catalog

@app.get("/api/rav-tzvi/search")
def search_rav_tzvi(q: str = Query("", description="Search query across all folders")):
    """
    Lightning-fast in-memory search across all Rav Tzvi library sections.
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
                target_d, _, _ = resolve_rav_tzvi_path(item["subpath"])
                if not target_d or not target_d.exists():
                    continue
                folders.append({
                    "name": item["name"],
                    "subpath": item["subpath"],
                    "folder_path": item["folder_path"],
                    "audio_count": 0
                })
            else:
                target_f, _, _ = resolve_rav_tzvi_path(item["subpath"])
                if not target_f or not target_f.exists():
                    continue
                files.append({
                    "filename": item["filename"],
                    "subpath": item["subpath"],
                    "folder_path": item["folder_path"],
                    "size_mb": item["size_mb"],
                    "modified_at": item["modified_at"],
                    "is_video": item.get("is_video", False),
                    "is_doc": item.get("is_doc", False),
                    "is_image": item.get("is_image", False)
                })
            if len(folders) + len(files) >= 150:
                break

    result = {
        "query": q,
        "folders": folders,
        "files": files,
        "total_items": len(folders) + len(files)
    }
    _RAV_TZVI_SEARCH_CACHE[query] = (now, result)
    return JSONResponse(result, headers={"Cache-Control": "no-store, no-cache, must-revalidate"})

def docx_to_html(file_path: Path) -> str:
    """
    Parses a DOCX file and returns structured HTML with full Hebrew RTL formatting,
    headings, paragraphs, lists, bold, italic, underline, and tables.
    Works with standard library zipfile and xml.etree without external dependencies.
    """
    # If mammoth is available, try it first
    try:
        import mammoth
        with open(file_path, "rb") as docx_file:
            result = mammoth.convert_to_html(docx_file)
            if result.value and len(result.value.strip()) > 0:
                return f"<div class='doc-body-inner'>{result.value}</div>"
    except Exception:
        pass

    W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"

    def get_tag(elem) -> str:
        tag = elem.tag
        if tag.startswith(f"{{{W_NS}}}"):
            return tag[len(f"{{{W_NS}}}"):]
        return tag.split("}")[-1] if "}" in tag else tag

    def parse_run(r_elem) -> str:
        is_bold = False
        is_italic = False
        is_underline = False
        
        r_pr = r_elem.find(f"{{{W_NS}}}rPr")
        if r_pr is not None:
            for child in r_pr:
                ctag = get_tag(child)
                cval = child.attrib.get(f"{{{W_NS}}}val", "1").lower()
                if cval not in ("0", "false"):
                    if ctag == "b":
                        is_bold = True
                    elif ctag == "i":
                        is_italic = True
                    elif ctag == "u":
                        is_underline = True

        run_text = []
        for child in r_elem:
            ctag = get_tag(child)
            if ctag == "t":
                t = child.text or ""
                escaped = html.escape(t)
                run_text.append(escaped)
            elif ctag == "br":
                run_text.append("<br>")
            elif ctag == "tab":
                run_text.append("&emsp;")

        res = "".join(run_text)
        if not res:
            return ""
        if is_bold:
            res = f"<strong>{res}</strong>"
        if is_italic:
            res = f"<em>{res}</em>"
        if is_underline:
            res = f"<u>{res}</u>"
        return res

    def parse_p(p_elem) -> str:
        align = "right"
        is_heading = False
        heading_lvl = 1
        is_bullet = False

        p_pr = p_elem.find(f"{{{W_NS}}}pPr")
        if p_pr is not None:
            jc = p_pr.find(f"{{{W_NS}}}jc")
            if jc is not None:
                val = jc.attrib.get(f"{{{W_NS}}}val", "").lower()
                if val in ("center", "centre"):
                    align = "center"
                elif val in ("left", "start"):
                    align = "left"
                elif val in ("right", "end"):
                    align = "right"
                elif val == "both":
                    align = "justify"

            p_style = p_pr.find(f"{{{W_NS}}}pStyle")
            if p_style is not None:
                sval = p_style.attrib.get(f"{{{W_NS}}}val", "").lower()
                if "heading1" in sval or "title" in sval:
                    is_heading = True
                    heading_lvl = 1
                elif "heading2" in sval:
                    is_heading = True
                    heading_lvl = 2
                elif "heading3" in sval:
                    is_heading = True
                    heading_lvl = 3
                elif any(c in sval for c in ["heading", "כותרת"]):
                    is_heading = True
                    heading_lvl = 2

            num_pr = p_pr.find(f"{{{W_NS}}}numPr")
            if num_pr is not None:
                is_bullet = True

        runs_html = []
        for child in p_elem:
            if get_tag(child) == "r":
                runs_html.append(parse_run(child))

        line = "".join(runs_html).strip()
        if not line:
            return "<p class='doc-empty-p'>&nbsp;</p>"

        style_attr = f"style='text-align: {align};'"
        if is_heading:
            return f"<h{heading_lvl} class='doc-heading' {style_attr}>{line}</h{heading_lvl}>"
        elif is_bullet:
            return f"<div class='doc-list-item' {style_attr}><span class='doc-bullet'>•</span> {line}</div>"
        else:
            return f"<p class='doc-p' {style_attr}>{line}</p>"

    def parse_tbl(tbl_elem) -> str:
        rows = []
        for tr in tbl_elem.findall(f"{{{W_NS}}}tr"):
            cells = []
            for tc in tr.findall(f"{{{W_NS}}}tc"):
                cell_parts = []
                for p in tc.findall(f"{{{W_NS}}}p"):
                    p_res = parse_p(p)
                    if p_res:
                        cell_parts.append(p_res)
                cells.append(f"<td class='doc-td'>{''.join(cell_parts) or '&nbsp;'}</td>")
            if cells:
                rows.append(f"<tr class='doc-tr'>{''.join(cells)}</tr>")
        if not rows:
            return ""
        return f"<table class='doc-table'><tbody>{''.join(rows)}</tbody></table>"

    try:
        if not zipfile.is_zipfile(file_path):
            return "<p style='color: #ef4444;'>הקובץ אינו קובץ DOCX תקין או שנפגם.</p>"

        with zipfile.ZipFile(file_path, "r") as docx_zip:
            if "word/document.xml" not in docx_zip.namelist():
                return "<p style='color: #ef4444;'>לא נמצא תוכן מסמך בקובץ הוורד.</p>"
            
            xml_data = docx_zip.read("word/document.xml")
            root = ET.fromstring(xml_data)
            body = root.find(f"{{{W_NS}}}body")
            if body is None:
                return "<p>(מסמך ריק)</p>"

            output = []
            for child in body:
                ctag = get_tag(child)
                if ctag == "p":
                    p_res = parse_p(child)
                    if p_res:
                        output.append(p_res)
                elif ctag == "tbl":
                    tbl_res = parse_tbl(child)
                    if tbl_res:
                        output.append(tbl_res)

            return f"<div class='doc-body-inner'>{''.join(output)}</div>" if output else "<p>(מסמך ריק מתוכן)</p>"
    except Exception as e:
        return f"<p style='color: #ef4444;'>שגיאה בקריאת מסמך DOCX: {html.escape(str(e))}</p>"

def extract_text_from_doc(file_path: Path) -> str:
    """Extracts readable Hebrew and Unicode text from legacy .doc and RTF files."""
    # Try soffice (LibreOffice) headless conversion if installed on server
    try:
        import subprocess, tempfile
        with tempfile.TemporaryDirectory() as tmpdir:
            cmd = ["soffice", "--headless", "--convert-to", "html:XHTML Writer File", "--outdir", tmpdir, str(file_path)]
            res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=12)
            out_files = list(Path(tmpdir).glob("*.html"))
            if out_files and out_files[0].stat().st_size > 0:
                html_txt = out_files[0].read_text(encoding="utf-8", errors="ignore")
                body_match = re.search(r'<body[^>]*>(.*?)</body>', html_txt, re.DOTALL | re.IGNORECASE)
                if body_match and len(body_match.group(1).strip()) > 0:
                    return f"<div class='doc-body-inner'>{body_match.group(1)}</div>"
    except Exception:
        pass

    try:
        data = file_path.read_bytes()
        extracted_lines = []
        
        # Try UTF-16LE decoding (standard for Microsoft Word binary strings)
        try:
            u16 = data.decode("utf-16le", errors="ignore")
            lines = [l.strip() for l in re.split(r'[\r\n\x00-\x08\x0b\x0c\x0e-\x1f]+', u16) if len(l.strip()) >= 3]
            hebrew_lines = [l for l in lines if any('\u0590' <= c <= '\u05FF' for c in l)]
            if len(hebrew_lines) >= 3:
                extracted_lines = hebrew_lines
        except Exception:
            pass

        if not extracted_lines:
            # Try Windows-1255 decoding
            try:
                cp = data.decode("cp1255", errors="ignore")
                lines = [l.strip() for l in re.split(r'[\r\n\x00-\x08\x0b\x0c\x0e-\x1f]+', cp) if len(l.strip()) >= 3]
                hebrew_lines = [l for l in lines if any('\u0590' <= c <= '\u05FF' for c in l)]
                if len(hebrew_lines) >= 3:
                    extracted_lines = hebrew_lines
            except Exception:
                pass

        if extracted_lines:
            out = ["<div class='doc-legacy-notice'><small>📄 תצוגת טקסט מחולצת מקובץ Word ישן (.doc)</small></div>"]
            for l in extracted_lines:
                out.append(f"<p class='doc-p'>{html.escape(l)}</p>")
            return f"<div class='doc-body-inner'>{''.join(out)}</div>"
        return "<p class='doc-notice'>קובץ Word בתבנית ישנה (.doc). מומלץ להמיר ל-DOCX לתצוגה מעוצבת מלאה.</p>"
    except Exception as e:
        return f"<p style='color: #ef4444;'>לא ניתן לפענח מסמך: {html.escape(str(e))}</p>"

def text_to_html(file_path: Path) -> str:
    for enc in ["utf-8-sig", "utf-8", "cp1255", "windows-1255", "iso-8859-8"]:
        try:
            txt = file_path.read_text(encoding=enc)
            lines = txt.splitlines()
            out = [f"<p class='doc-p'>{html.escape(l) if l.strip() else '&nbsp;'}</p>" for l in lines]
            return f"<div class='doc-body-inner'>{''.join(out)}</div>"
        except Exception:
            continue
    return "<p style='color: #ef4444;'>לא ניתן לקרוא את קובץ הטקסט.</p>"

@app.get("/api/rav-tzvi/view-doc")
def view_document_rav_tzvi(file: str = Query(..., description="Relative file subpath"), token: str = Query(None), request: Request = None):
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
        html_content = docx_to_html(file_path)
        return JSONResponse({
            "status": "ok",
            "type": "html",
            "filename": file_path.name,
            "html": html_content
        })
    elif ext in (".doc", ".dot", ".rtf", ".odt", ".wps"):
        html_content = extract_text_from_doc(file_path)
        return JSONResponse({
            "status": "ok",
            "type": "html",
            "filename": file_path.name,
            "html": html_content
        })
    elif ext == ".txt":
        html_content = text_to_html(file_path)
        return JSONResponse({
            "status": "ok",
            "type": "html",
            "filename": file_path.name,
            "html": html_content
        })
    elif ext == ".pdf":
        return JSONResponse({
            "status": "ok",
            "type": "pdf",
            "filename": file_path.name,
            "stream_url": f"/api/rav-tzvi/stream?file={quote(file)}&token={token}"
        })
    elif ext in getattr(config, "SUPPORTED_IMAGE_EXTENSIONS", set()):
        return JSONResponse({
            "status": "ok",
            "type": "image",
            "filename": file_path.name,
            "stream_url": f"/api/rav-tzvi/stream?file={quote(file)}&token={token}"
        })
    else:
        return JSONResponse({
            "status": "ok",
            "type": "html",
            "filename": file_path.name,
            "html": f"<p class='doc-notice'>קובץ מסוג {html.escape(ext)} זמין לצפייה באוויר בלבד דרך האתר. הורדת הקובץ חסומה.</p>"
        })

@app.get("/api/rav-tzvi/stream")
def stream_rav_tzvi(file: str = Query(..., description="Relative file subpath"), token: str = Query(None), request: Request = None):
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
            body_html = docx_to_html(file_path)
        else:
            body_html = extract_text_from_doc(file_path)

        page_html = f"""<!DOCTYPE html>
<html lang="he" dir="rtl">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>{html.escape(file_path.name)} | קריאת מסמך באוויר</title>
  <link rel="preconnect" href="https://fonts.googleapis.com">
  <link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
  <link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=Assistant:wght@300;400;500;600;700;800&display=swap">
  <style>
    * {{ box-sizing: border-box; }}
    body {{
      margin: 0;
      padding: 0;
      background: #f1f5f9;
      color: #0f172a;
      font-family: 'Assistant', sans-serif;
      direction: rtl;
      -webkit-touch-callout: none;
      -webkit-user-select: none;
      user-select: none;
    }}
    .top-bar {{
      position: sticky;
      top: 0;
      z-index: 1000;
      background: #0f172a;
      color: #f8fafc;
      padding: 14px 24px;
      display: flex;
      align-items: center;
      justify-content: space-between;
      box-shadow: 0 4px 12px rgba(0, 0, 0, 0.15);
    }}
    .doc-title {{
      font-size: 18px;
      font-weight: 700;
      display: flex;
      align-items: center;
      gap: 10px;
    }}
    .badge {{
      background: #2563eb;
      color: #fff;
      font-size: 12px;
      padding: 3px 8px;
      border-radius: 6px;
      font-weight: 600;
    }}
    .security-notice {{
      font-size: 13px;
      color: #94a3b8;
      display: flex;
      align-items: center;
      gap: 6px;
    }}
    .doc-container {{
      max-width: 860px;
      margin: 32px auto 80px auto;
      background: #ffffff;
      padding: 48px 60px;
      border-radius: 14px;
      box-shadow: 0 4px 25px rgba(0, 0, 0, 0.07);
      border: 1px solid #e2e8f0;
      position: relative;
      min-height: 85vh;
      font-size: 18px;
      line-height: 1.85;
    }}
    .doc-container h1, .doc-container h2, .doc-container h3 {{
      color: #0f172a;
      font-weight: 800;
      margin-top: 1.4em;
      margin-bottom: 0.5em;
    }}
    .doc-container h1 {{ font-size: 26px; border-bottom: 2px solid #e2e8f0; padding-bottom: 8px; }}
    .doc-container h2 {{ font-size: 22px; }}
    .doc-container h3 {{ font-size: 19px; }}
    .doc-container p {{
      margin: 0 0 1.1em 0;
      text-align: justify;
    }}
    .doc-container table {{
      width: 100%;
      border-collapse: collapse;
      margin: 1.5em 0;
    }}
    .doc-container td, .doc-container th {{
      border: 1px solid #e2e8f0;
      padding: 10px 14px;
    }}
    .doc-container img {{
      max-width: 100%;
      height: auto;
      pointer-events: none;
      -webkit-user-drag: none;
    }}
    .watermark {{
      position: fixed;
      top: 50%;
      left: 50%;
      transform: translate(-50%, -50%) rotate(-30deg);
      font-size: 42px;
      font-weight: 800;
      color: rgba(15, 23, 42, 0.04);
      pointer-events: none;
      white-space: nowrap;
      z-index: 500;
    }}
    @media print {{
      body * {{ display: none !important; }}
      body::before {{
        content: "הדפסת מסמכי הישיבה חסומה להגנה על זכויות יוצרים." !important;
        display: block !important;
        font-size: 24pt !important;
        text-align: center !important;
        margin-top: 200px !important;
      }}
    }}
  </style>
</head>
<body oncontextmenu="return false;">
  <div class="top-bar">
    <div class="doc-title">
      <span>📄</span>
      <span>{html.escape(file_path.name)}</span>
      <span class="badge">צפייה באוויר בלבד</span>
    </div>
    <div class="security-notice">
      <span>🔒</span>
      <span>קריאה בלבד • הורדה והעתקה חסומות</span>
    </div>
  </div>

  <div class="watermark">
    מו"ר הרב צבי קוסטינר שליט"א • ישיבת מדברה כעדן • לצפייה בלבד
  </div>

  <main class="doc-container">
    {body_html}
  </main>

  <script>
    document.addEventListener('contextmenu', e => e.preventDefault());
    document.addEventListener('copy', e => e.preventDefault());
    document.addEventListener('cut', e => e.preventDefault());
    document.addEventListener('keydown', e => {{
      if (e.key === 'F12' || e.keyCode === 123) {{
        e.preventDefault();
        e.stopPropagation();
        return;
      }}
      if ((e.ctrlKey || e.metaKey) && e.shiftKey) {{
        const k = e.key.toLowerCase();
        if (['i', 'j', 'c', 'k'].includes(k)) {{
          e.preventDefault();
          e.stopPropagation();
          return;
        }}
      }}
      if (e.ctrlKey || e.metaKey) {{
        const k = e.key.toLowerCase();
        if (['s', 'p', 'c', 'u', 'a', 'x'].includes(k)) {{
          e.preventDefault();
        }}
      }}
    }});
  </script>
</body>
</html>"""
        return HTMLResponse(content=page_html, status_code=200, headers={"Content-Type": "text/html; charset=utf-8"})

    is_image = ext in getattr(config, "SUPPORTED_IMAGE_EXTENSIONS", set())
    is_doc = ext in getattr(config, "SUPPORTED_DOCUMENT_EXTENSIONS", set())
    if is_image or is_doc:
        # Prevent raw downloading of any non-PDF document
        if is_doc and ext not in (".pdf", ".txt"):
            return HTMLResponse(
                content="<h2 style='text-align:center;direction:rtl;margin-top:50px;font-family:sans-serif;'>קובץ זה זמין לקריאה וצפייה בלבד דרך האתר.</h2>",
                status_code=403
            )
        mime, _ = mimetypes.guess_type(str(file_path))
        mime = mime or "application/octet-stream"
        return FileResponse(
            path=file_path,
            media_type=mime,
            filename=file_path.name,
            content_disposition_type="inline",
        )

    return stream_audio_file(file_path, request)

@app.get("/api/rav-tzvi/debug")
def debug_rav_tzvi(refresh: bool = False):
    global _RAV_TZVI_SOURCES_CACHE, _RAV_TZVI_CACHE_TIME
    if refresh:
        _RAV_TZVI_SOURCES_CACHE = None
        _RAV_TZVI_CACHE_TIME = 0.0
    sources = get_rav_tzvi_sources()
    return {
        "is_mounted": is_network_share_mounted(),
        "mount_point": str(config.NETWORK_MOUNT_POINT),
        "mount_exists": config.NETWORK_MOUNT_POINT.exists(),
        "sources": {k: {"display_name": v["display_name"], "path": str(v["path"]), "exists": v["path"].exists()} for k, v in sources.items()}
    }

@app.get("/rav-tzvi")
def rav_tzvi_page():
    """Serves the Explorer-like Protected Streamer for Rav Tzvi Kostiner's Shiurim."""
    for candidate in [STATIC_DIR / "rav_tzvi.html", TEMPLATES_DIR / "rav_tzvi.html"]:
        if candidate.exists():
            return FileResponse(str(candidate))
    return HTMLResponse("<h1>Rav Tzvi Library Loading... (rav_tzvi.html not found)</h1>", status_code=404)


@app.get("/api/debug/upload-status")
def debug_upload_status(request: Request):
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
        "cifs_mounts": [l.strip() for l in proc_mounts.splitlines() if "cifs" in l.lower() or "smb" in l.lower()],
        "fstab_upload_lines": [l.strip() for l in fstab_content.splitlines() if "upload" in l.lower() or "העלאת" in l]
    }
