import hashlib
import mimetypes
import secrets
import shutil
import subprocess
import threading
from pathlib import Path
from typing import Dict, Iterator, Optional, Tuple
from urllib.parse import quote

from fastapi import HTTPException, Request
from fastapi.responses import FileResponse, StreamingResponse

import config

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
                if path.startswith("/api/audio") or path.startswith("/api/rav-tzvi/stream"):
                    # Pass through raw uncompressed audio/media bytes directly
                    await self.app(scope, receive, send)
                    return
            await self.gzip_middleware(scope, receive, send)
except Exception:
    SafeGZipMiddleware = None  # type: ignore[assignment]


TRANSCODED_CACHE_DIR = config.DATA_DIR / "transcoded_cache"
TRANSCODED_CACHE_DIR.mkdir(parents=True, exist_ok=True)

STREAM_CHUNK_SIZE = 128 * 1024  # 128KB streaming chunks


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
        str(job.temp_mp3),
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
                str(job.temp_mp3),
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
    TRANSCODED_CACHE_DIR.mkdir(parents=True, exist_ok=True)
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


def _iter_file_chunks(
    file_path: Path,
    start: int,
    length: int,
    chunk_size: int = STREAM_CHUNK_SIZE,
) -> Iterator[bytes]:
    """Yields fixed-size chunks from file_path starting at byte offset `start`."""
    with open(file_path, "rb") as f:
        f.seek(start)
        remaining = length
        while remaining > 0:
            read_size = min(chunk_size, remaining)
            data = f.read(read_size)
            if not data:
                break
            remaining -= len(data)
            yield data


def _build_inline_disposition(filename: str) -> str:
    ascii_fallback = filename.encode("ascii", "ignore").decode("ascii").replace('"', "") or "audio"
    encoded = quote(filename)
    return f'inline; filename="{ascii_fallback}"; filename*=UTF-8\'\'{encoded}'


def serve_static_audio_range(file_path: Path, mime_type: str, request: Optional[Request] = None):
    """
    Serves static audio files with full HTTP 200 / 206 Partial Content / 416 Range support,
    streaming 128KB chunks with an exact Content-Length header to avoid loading large slices into RAM.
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
            "Content-Encoding": "identity",
            "Cache-Control": "private, max-age=86400",
            "Content-Disposition": _build_inline_disposition(file_path.name),
        }
        return StreamingResponse(
            _iter_file_chunks(file_path, 0, file_size),
            status_code=200,
            media_type=mime_type,
            headers=headers,
        )

    try:
        raw_range = range_header.strip()
        if not raw_range.lower().startswith("bytes="):
            raise ValueError(f"Unsupported range unit: {raw_range}")
        byte_range = raw_range[6:].split(",")[0].strip().split("-")
        if len(byte_range) != 2:
            raise ValueError(f"Malformed range header: {raw_range}")

        start_str, end_str = byte_range[0].strip(), byte_range[1].strip()
        if not start_str and end_str:
            # Suffix range: bytes=-N
            suffix_len = int(end_str)
            if suffix_len <= 0:
                raise HTTPException(
                    status_code=416,
                    detail="Requested range not satisfiable",
                    headers={"Content-Range": f"bytes */{file_size}"},
                )
            start = max(file_size - suffix_len, 0)
            end = file_size - 1
        else:
            start = int(start_str)
            end = int(end_str) if end_str else file_size - 1

        end = min(end, file_size - 1)
        if start < 0 or start > end or start >= file_size:
            headers = {"Content-Range": f"bytes */{file_size}"}
            raise HTTPException(status_code=416, detail="Requested range not satisfiable", headers=headers)

        length = end - start + 1
        headers = {
            "Content-Range": f"bytes {start}-{end}/{file_size}",
            "Accept-Ranges": "bytes",
            "Content-Length": str(length),
            "Content-Encoding": "identity",
            "Cache-Control": "private, max-age=86400",
        }
        return StreamingResponse(
            _iter_file_chunks(file_path, start, length),
            status_code=206,
            media_type=mime_type,
            headers=headers,
        )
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
    fallback_mime = mime or ("video/mp4" if ext in (".mp4", ".webm", ".mkv", ".mov") else "audio/mpeg")
    return serve_static_audio_range(file_path, fallback_mime, request)
