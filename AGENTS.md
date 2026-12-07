# AGENTS.md — Yeshiva Recorder Engineering Rules & Guardrails

This file is automatically loaded by Antigravity and coding agents working in `yeshiva-recorder`.
All rules below are **non-negotiable**. Violating them causes production regressions, data loss on student recorders, broken SMB mounts, or service disruption for live yeshiva students.

---

## 1. System Topology & File Ownership Map

- **Production Ubuntu Server:** `192.168.1.244`, user `lessons`, repo `/home/lessons/yeshiva-recorder` (Git-synced to `origin/main`).
  - `web.service`: FastAPI / Uvicorn (`web.server:app`) on port `8000`.
  - `recorder.service`: `main.py` running `core/watcher.py` + background `core/usb_ingest.py` daemon.
- **Windows File Server:** `192.168.1.102` (`mdserver`), mounted on Ubuntu via CIFS/SMB:
  - `/mnt/yeshiva_share` → `//mdserver/שיעורי שמע` (sorting target: `שיעורי השבוע`)
  - `/mnt/yeshiva_upload` → `//mdserver/העלאת שיעורים`

### Codebase Map (Put New Code in the Right Layer)

| Path | Ownership |
| :--- | :--- |
| `config.py` | Paths, SMB mount checks (`is_path_mounted`, `is_network_share_mounted`, `get_final_target_dir`, `get_upload_dirs`), media extension sets (`USB_AUDIO_EXTENSIONS`, `SUPPORTED_MEDIA_EXTENSIONS`). |
| `main.py` | CLI entry point for `recorder.service`. |
| `core/usb_ingest.py` | Headless Linux USB auto-mount (`lsblk`), stale mount cleanup, drive label detection, atomic `.part` copy + SHA-256 verification + guarded source deletion. |
| `core/watcher.py` | `data/incoming/` watcher, Hebrew filename generation, recorder subfolder routing, offline buffer sync, USB thread watchdog. |
| `core/hebrew_date.py` | Multi-tier recording timestamp extraction (filename, Sony ICD header, stat, audio metadata) & `pyluach` Hebrew date formatting. |
| `core/file_manager.py` | `calculate_sha256`, `get_unique_filepath`, `safe_move`, `apply_id3_tags`, `record_history`. |
| `web/server.py` | **KEEP SLIM (~150 lines).** FastAPI app wiring, `lifespan`, `SafeGZipMiddleware`, static cache headers, router includes, and `_ServerModule` backwards-compat proxy. |
| `web/auth.py` | Session tokens (`yeshiva_session`, 12h sliding TTL), per-IP login rate limiting, `_is_safe_lesson_path()`. |
| `web/db.py` | SQLite WAL (`data/yeshiva.db`) schema (`kv_meta`, `notes`, `recorder_sources`, `recorder_aliases`, `history`), CRUD, idempotent legacy JSON migration. |
| `web/storage.py` | Domain logic over `web/db.py`, recorder label/alias normalization, physical folder migration, SMB folder explorer & background folder cache. |
| `web/services/streaming.py` | `SafeGZipMiddleware`, HTTP 200/206/416 chunked Range streaming, FFmpeg 192k MP3 transcoding cache (`data/transcoded_cache/`). |
| `web/services/locator.py` | Sub-20ms lesson locator, Windows UNC/drive path translation, fuzzy Hebrew matching. |
| `web/services/doc_viewer.py` | Protected HTML viewer for `.docx`/`.doc`/`.txt` + `sanitize_html()` XSS sanitizer. |
| `web/routers/admin.py` | Auth routes, `/admin`, `/student`, lesson classification/editing/deletion, notes API, `/api/debug/upload-status`. |
| `web/routers/rav_tzvi.py` | `/rav-tzvi` student portal, short-lived stream tokens, `resolve_rav_tzvi_path()`, browse/search/view-doc/stream, `/api/rav-tzvi/debug`. |
| `web/static/`, `web/templates/` | Frontend assets and Jinja2 templates. |
| `client_tools/` | Windows right-click context menu installers for student notes. |
| `tests/` | 81 pytest test cases across 7 test modules; `tests/conftest.py` enforces full `tmp_path` + SQLite + cache isolation. |

---

## 2. Git, CI & Deployment Guardrails

1. **`main` is the single source of truth.** NEVER run `git push --force` (or `--force-with-lease`) to `main`.
2. **NEVER edit live code directly on the Ubuntu server** and **NEVER deploy via manual `tar+scp` or ad-hoc file copies.** Every production change MUST be committed to Git, pushed to `origin/main`, and pulled on the server via `git pull --ff-only origin main`.
3. **CI MUST be green before deploying.** GitHub Actions (`.github/workflows/ci.yml`) runs on every push/PR to `main`:
   - `python -m compileall -q config.py main.py core web`
   - `ruff check --select E9,F63,F7,F82 config.py main.py core web`
   - `pytest -v`
4. **ALWAYS deploy via `deploy.ps1`** (which executes `git pull --ff-only origin main`, installs requirements, runs `setup_server_keepalive.sh`, and restarts `web.service` + `recorder.service`). If only documentation or `.agents/` files changed, sync the server with `git pull --ff-only origin main` without restarting services.
5. **NEVER commit secrets** (SSH passwords, `/etc/yeshiva_smb.cred`, `.env` files, or production DB/audio files).

---

## 3. Storage, Concurrency & Lifecycle Guardrails

1. **SQLite WAL is the sole primary state store (`web/db.py` → `data/yeshiva.db`).** ALL persistent state (`notes`, `recorder_sources`, `recorder_aliases`, `history`) MUST be read/written through `web/db.py` (via `web/storage.py` or `core/file_manager.py`). NEVER add new raw JSON state files with read-modify-write races.
2. **No stale cross-process in-memory state.** `web.service` and `recorder.service` are separate OS processes sharing `data/yeshiva.db`. Never introduce an in-memory cache as the authoritative source across processes without SQLite backing (and always invalidate caches on writes).
3. **NEVER spawn background threads or perform network/disk crawling at `import` time.** Use FastAPI `lifespan` in `web/server.py` (e.g., `storage.start_folder_cache_prewarm()`). Import-time threads break pytest isolation and hang CLI tools.
4. **Preserve `web/server.py` slimness.** Put new HTTP routes in `web/routers/` and reusable logic in `web/services/`. Keep `_PROXY_ATTRS` in `web/server.py` synced if renaming/moving any legacy symbol used by tests.

---

## 4. Security & Data Safety Guardrails

1. **Path traversal protection is mandatory:**
   - Admin/lesson file endpoints MUST validate user-supplied paths with `web.auth._is_safe_lesson_path()`.
   - Rav Tzvi portal endpoints MUST resolve paths strictly via `web.routers.rav_tzvi.resolve_rav_tzvi_path()` (blocks `..` and symlink escapes outside section roots).
   - Folder creation/listing MUST stay inside `web.storage._get_allowed_folder_roots()` / `get_explorer_root()`.
2. **NEVER expose debug or admin endpoints without authentication.** `/api/debug/upload-status`, `/api/rav-tzvi/debug`, and all `/api/lessons/*`, `/api/folders/*`, `/api/notes/*` routes MUST check `auth.is_authenticated(request)` and return `401` if unauthenticated.
3. **NEVER overwrite existing audio files.** ALWAYS use `core.file_manager.get_unique_filepath()` before moving/renaming files instead of blindly calling `os.replace()` onto an existing filename.
4. **ALWAYS use `core.file_manager.safe_move()` for cross-filesystem moves** (e.g., local disk ↔ SMB mount `/mnt/yeshiva_share` or `/mnt/yeshiva_upload`). It stages to `.tmp_*`, verifies exact byte size, atomically replaces, and deletes the source only on success.
5. **NEVER delete source files on USB recorders without SHA-256 verification.** `core/usb_ingest.py` MUST verify file size, audio header integrity (`verify_audio_integrity`), AND `calculate_sha256(source) == calculate_sha256(temp_target)` before promoting and unlinking the source.
6. **NEVER delete non-empty folders or remaining files on error during migrations.** In `web/storage.migrate_recorder_folder_on_disk()`, remove old folders ONLY via `rmdir()` after confirming they are genuinely empty.
7. **ALWAYS sanitize HTML in `web/services/doc_viewer.py`.** Any HTML produced by `mammoth`, `soffice` (LibreOffice), or external converters MUST pass through `sanitize_html()` before injection into `build_protected_doc_page()`.

---

## 5. USB & Linux Server Hygiene Guardrails

1. **ALWAYS use `config.USB_AUDIO_EXTENSIONS`** (NEVER `config.AUDIO_EXTENSIONS` — it does not exist and will raise `AttributeError`).
2. **ALWAYS filter empty/phantom block devices in `lsblk`:** In `core/usb_ingest.py`, ignore nodes with `size_bytes <= 0` and ignore `TYPE == "disk"` nodes with empty `FSTYPE` (prevents repeated mount failures on empty card readers / unpartitioned disks).
3. **ALWAYS use `sudo -n` (non-interactive) with backoff/cooldown** for mount/umount/mkdir/rmdir/rm operations in `core/usb_ingest.py` (`_MOUNT_FAILURE_BACKOFF`, `_STALE_CLEANUP_COOLDOWN`) so the daemon never hangs waiting for a password or spams systemd journals.
4. **NEVER break `/etc/sudoers.d/yeshiva-usb-mount` ownership or permissions.** In `setup_server_keepalive.sh`, ALWAYS validate with `visudo -cf`, set `sudo chown root:root /etc/sudoers.d/yeshiva-usb-mount`, and set `sudo chmod 440 /etc/sudoers.d/yeshiva-usb-mount`.
5. **NEVER treat CIFS/SMB/NFS network shares as removable USB drives** in `get_removable_mounts()`.
6. **Keep SMB mounts soft with valid CIFS options (`soft,echo_interval=10`)** in `setup_server_keepalive.sh` and `setup_smb_mount.sh` so Windows server hiccups never freeze Python worker processes in uninterruptible D-state. **NEVER use NFS-only `timeo=` on CIFS mounts** — the Linux kernel rejects it with `cifs: Unknown parameter 'timeo'` (`mount error(22): Invalid argument`) on reboot.

---

## 6. Student Continuity & Backwards Compatibility

1. **Keep student-facing routes and contracts backwards-compatible:**
   - `/rav-tzvi` (protected audio/video/document streaming portal + `/api/rav-tzvi/*`)
   - `/student` and `POST /api/student/notes` (used by Windows right-click tools in `client_tools/`)
   - `ADMIN_PASSWORD` default remains `"Audio8"` (intentional yeshiva operational decision; configurable via `ADMIN_PASSWORD` env var in `web.service`).
2. **Zero unnecessary downtime:** Students listen to shiurim throughout the day and night seder. Never restart `web.service` unnecessarily, never break Range/206 streaming (keep `/api/audio` and `/api/rav-tzvi/stream` exempt in `SafeGZipMiddleware`), and keep `check_sunset=False` as default for `get_hebrew_date_str()` so evening/night seder recordings stay on the same day until midnight.

---

## 7. Line Endings & Testing Discipline

1. **Respect `.gitattributes` strictly:**
   - **LF (`\n`):** `.py`, `.sh`, `.service`, `.js`, `.css`, `.html`, `.json`, `.md`, `.yml`, `.yaml`, `.ini`, `.txt`
   - **CRLF (`\r\n`):** `.bat`, `.ps1`, `.reg`, `.url`
   - Never introduce CRLF into `.sh`, `.service`, or `.py` files (breaks Linux bash/systemd and dirties `git status` on the Ubuntu server).
2. **Test every change:** Add or update pytest tests under `tests/`. Rely on `tests/conftest.py`'s `isolated_env` fixture (do not touch real `data/` or `/mnt/yeshiva_share`). If you add a new module-level cache, reset it in `tests/conftest.py:_reset_all_caches()`.
3. **For detailed step-by-step dev, test, deploy, and troubleshooting procedures,** activate the workspace skill `.agents/skills/yeshiva-recorder-dev/SKILL.md`.
