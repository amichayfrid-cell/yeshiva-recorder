from contextlib import asynccontextmanager
from pathlib import Path
import sys
import types
from typing import Any, Dict, Tuple

from fastapi import FastAPI, Request
from fastapi.staticfiles import StaticFiles

from web import auth, storage
from web.routers import admin as admin_router
from web.routers import rav_tzvi as rav_tzvi_router
from web.services import doc_viewer, locator, streaming


@asynccontextmanager
async def lifespan(_app: FastAPI):
    prewarm = getattr(storage, "start_folder_cache_prewarm", None)
    if callable(prewarm):
        try:
            prewarm()
        except Exception as e:
            print(f"[Server] Folder cache prewarm skipped: {e}")
    yield


app = FastAPI(title="מערכת מיון שיעורי הישיבה", version="2.0.0", lifespan=lifespan)

if streaming.SafeGZipMiddleware is not None:
    try:
        app.add_middleware(streaming.SafeGZipMiddleware, minimum_size=1000)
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
templates = admin_router.templates

app.include_router(admin_router.router)
app.include_router(rav_tzvi_router.router)


# Backwards-compatibility symbol table proxied live to owning submodules so that
# both attribute reads and monkeypatch/assignment writes on `web.server` stay in sync.
_PROXY_ATTRS: Dict[str, Tuple[Any, str]] = {
    # Auth & security
    "ADMIN_PASSWORD": (auth, "ADMIN_PASSWORD"),
    "COOKIE_NAME": (auth, "COOKIE_NAME"),
    "ACTIVE_SESSIONS": (auth, "ACTIVE_SESSIONS"),
    "SESSION_EXPIRY": (auth, "SESSION_EXPIRY"),
    "is_authenticated": (auth, "is_authenticated"),
    "clear_login_rate_limits": (auth, "clear_login_rate_limits"),
    "_is_safe_lesson_path": (auth, "_is_safe_lesson_path"),
    # Streaming & transcoding
    "TRANSCODED_CACHE_DIR": (streaming, "TRANSCODED_CACHE_DIR"),
    "SafeGZipMiddleware": (streaming, "SafeGZipMiddleware"),
    "TranscodeJob": (streaming, "TranscodeJob"),
    "_run_ffmpeg_transcode_job": (streaming, "_run_ffmpeg_transcode_job"),
    "get_or_start_transcode_job": (streaming, "get_or_start_transcode_job"),
    "prune_transcode_cache": (streaming, "prune_transcode_cache"),
    "serve_static_audio_range": (streaming, "serve_static_audio_range"),
    "stream_transcoded_mp3": (streaming, "stream_transcoded_mp3"),
    "stream_audio_file": (streaming, "stream_audio_file"),
    # Locator & Hebrew normalization
    "_FILE_LOCATION_CACHE": (locator, "_FILE_LOCATION_CACHE"),
    "is_network_share_mounted": (locator, "is_network_share_mounted"),
    "get_sorting_dir": (locator, "get_sorting_dir"),
    "normalize_hebrew_string": (locator, "normalize_hebrew_string"),
    "hebrew_compare_key": (locator, "hebrew_compare_key"),
    "hebrew_keys_match": (locator, "hebrew_keys_match"),
    "resolve_path_with_fuzzy_hebrew": (locator, "resolve_path_with_fuzzy_hebrew"),
    "resolve_possible_local_paths": (locator, "resolve_possible_local_paths"),
    "locate_lesson_file": (locator, "locate_lesson_file"),
    # Document viewer
    "sanitize_html": (doc_viewer, "sanitize_html"),
    "docx_to_html": (doc_viewer, "docx_to_html"),
    "extract_text_from_doc": (doc_viewer, "extract_text_from_doc"),
    "text_to_html": (doc_viewer, "text_to_html"),
    "build_protected_doc_page": (doc_viewer, "build_protected_doc_page"),
    # Admin router caches & helpers
    "_PENDING_LESSONS_CACHE": (admin_router, "_PENDING_LESSONS_CACHE"),
    "_PENDING_LESSONS_CACHE_TIME": (admin_router, "_PENDING_LESSONS_CACHE_TIME"),
    "invalidate_pending_lessons_cache": (admin_router, "invalidate_pending_lessons_cache"),
    # Rav Tzvi router caches & helpers
    "STREAMING_TOKENS": (rav_tzvi_router, "STREAMING_TOKENS"),
    "_RAV_TZVI_SOURCES_CACHE": (rav_tzvi_router, "_RAV_TZVI_SOURCES_CACHE"),
    "_RAV_TZVI_CACHE_TIME": (rav_tzvi_router, "_RAV_TZVI_CACHE_TIME"),
    "_RAV_TZVI_BROWSE_CACHE": (rav_tzvi_router, "_RAV_TZVI_BROWSE_CACHE"),
    "_RAV_TZVI_SEARCH_CACHE": (rav_tzvi_router, "_RAV_TZVI_SEARCH_CACHE"),
    "_RAV_TZVI_CATALOG_CACHE": (rav_tzvi_router, "_RAV_TZVI_CATALOG_CACHE"),
    "_RAV_TZVI_CATALOG_TIME": (rav_tzvi_router, "_RAV_TZVI_CATALOG_TIME"),
    "is_rav_tzvi_name": (rav_tzvi_router, "is_rav_tzvi_name"),
    "find_rav_tzvi_in_folder": (rav_tzvi_router, "find_rav_tzvi_in_folder"),
    "find_rav_tzvi_archive": (rav_tzvi_router, "find_rav_tzvi_archive"),
    "find_noam_folder": (rav_tzvi_router, "find_noam_folder"),
    "get_rav_tzvi_sources": (rav_tzvi_router, "get_rav_tzvi_sources"),
    "resolve_rav_tzvi_path": (rav_tzvi_router, "resolve_rav_tzvi_path"),
    "get_rav_tzvi_catalog": (rav_tzvi_router, "get_rav_tzvi_catalog"),
}


# Seed module __dict__ with every proxied symbol so tools inspecting __dict__
# (such as pytest's monkeypatch.setattr) find the real attribute and restore via setattr.
for _attr_name, (_owner_mod, _owner_attr) in _PROXY_ATTRS.items():
    globals()[_attr_name] = getattr(_owner_mod, _owner_attr)


class _ServerModule(types.ModuleType):
    """Module proxy keeping legacy `web.server.<attr>` reads/writes synced with owning submodules."""

    def __getattribute__(self, name: str) -> Any:
        target = _PROXY_ATTRS.get(name)
        if target is not None:
            mod, attr = target
            return getattr(mod, attr)
        return types.ModuleType.__getattribute__(self, name)

    def __setattr__(self, name: str, value: Any) -> None:
        target = _PROXY_ATTRS.get(name)
        if target is not None:
            mod, attr = target
            setattr(mod, attr, value)
        types.ModuleType.__setattr__(self, name, value)

    def __delattr__(self, name: str) -> None:
        target = _PROXY_ATTRS.get(name)
        if target is not None:
            mod, attr = target
            if hasattr(mod, attr):
                delattr(mod, attr)
        types.ModuleType.__delattr__(self, name)

    def __dir__(self) -> list[str]:
        return sorted(set(types.ModuleType.__dir__(self)) | set(_PROXY_ATTRS))


sys.modules[__name__].__class__ = _ServerModule
