---
name: yeshiva-recorder-dev
description: >-
  Development, testing, GitHub CI verification, safe Git-based deployment via deploy.ps1,
  and live production troubleshooting runbook for Yeshiva Recorder (Ubuntu 192.168.1.244 +
  Windows SMB server mdserver). Use this skill whenever modifying code, adding endpoints or
  tests, deploying updates, or diagnosing recorder.service, web.service, SMB mounts, or USB
  ingestion issues in yeshiva-recorder.
---

# Yeshiva Recorder — Developer & Operations Runbook

Follow `AGENTS.md` at the repository root for all non-negotiable guardrails. Use this runbook for exact step-by-step execution.

---

## 1. Making a Code Change Safely

1. **Sync cleanly first:**
   ```bash
   git status -sb
   git pull --ff-only origin main
   ```
2. **Place code in the right layer:**
   - Configuration / SMB paths / extensions → `config.py` (always use `config.USB_AUDIO_EXTENSIONS`).
   - USB hardware ingestion → `core/usb_ingest.py` (must preserve `size <= 0` / empty-disk filtering, `sudo -n` + backoff, SHA-256 verification before unlink).
   - Folder watcher / naming / staging sync → `core/watcher.py`.
   - File safety / SHA-256 / ID3 / history → `core/file_manager.py` (always use `get_unique_filepath()` + `safe_move()`).
   - SQLite schema & CRUD → `web/db.py` (WAL mode, `data/yeshiva.db`).
   - Business storage, aliases, folder explorer → `web/storage.py`.
   - Streaming / transcoding / locator / doc viewer → `web/services/{streaming,locator,doc_viewer}.py`.
   - HTTP routes → `web/routers/{admin,rav_tzvi}.py` (keep `web/server.py` slim; never spawn threads at import time).
3. **Security checklist before saving:**
   - Every user-supplied path checked with `web.auth._is_safe_lesson_path()` or `resolve_rav_tzvi_path()`.
   - Every admin/debug endpoint protected with `if not auth.is_authenticated(request): raise HTTPException(status_code=401, detail="Unauthorized")`.
   - Any rendered HTML in `doc_viewer.py` wrapped in `sanitize_html()`.
   - File endings match `.gitattributes` (LF for `.py`/`.sh`/`.service`/`.md`/`.yml`/`.js`/`.css`/`.html`, CRLF for `.ps1`/`.bat`/`.reg`/`.url`).

---

## 2. Adding & Running Pytest Tests (with `conftest.py` Isolation)

The test suite (`tests/`, 81 tests across 7 modules) uses an `autouse=True` fixture `isolated_env` in `tests/conftest.py` that redirects:
- `config.DATA_DIR`, `INCOMING_DIR`, `LOCAL_STAGING_DIR`, `RAV_TZVI_DIR`, `NETWORK_MOUNT_POINT`, `NETWORK_TARGET_DIR`, `NETWORK_UPLOAD_MOUNT`, `LOCAL_UPLOAD_DIR`, `HISTORY_FILE` → `tmp_path`
- `web.db.DB_FILE` → `tmp_path/data/yeshiva.db` (fresh SQLite WAL DB initialized with `db.init_db(migrate=False)`)
- `web.server.TRANSCODED_CACHE_DIR` → `tmp_path/data/transcoded_cache`
- All module caches, sessions, rate-limit tables, streaming tokens, and DB connections via `_reset_all_caches()`.

### Guidelines for New Tests
- Use helper factories from `tests/conftest.py`: `make_valid_mp3_bytes()`, `make_valid_wav_bytes()`, `make_valid_docx()`, plus fixtures `client` (unauthenticated) and `auth_client` (authenticated admin cookie).
- If you add a new in-memory cache or module-level state in `core/` or `web/`, **reset it in `tests/conftest.py:_reset_all_caches()`** so tests never leak state across cases.
- Never depend on real `/mnt/yeshiva_share`, real USB devices, or `ffmpeg`/`soffice` being installed unless mocked or skipped gracefully.

### Local Verification Commands (Mirrors `.github/workflows/ci.yml`)
```bash
python -m compileall -q config.py main.py core web
ruff check --select E9,F63,F7,F82 config.py main.py core web
pytest -v
```
To run a single test file fast:
```bash
pytest -v tests/test_web_server.py
```

---

## 3. Committing, Pushing & Verifying GitHub Actions CI

1. **Review diff & line endings:**
   ```bash
   git status -sb
   git diff --stat
   ```
2. **Commit & push normally (NEVER force-push `main`):**
   ```bash
   git add <explicit files>
   git commit -m "Clear imperative description of the change"
   git push origin main
   ```
3. **Verify GitHub Actions CI is green** (check `https://github.com/amichayfrid-cell/yeshiva-recorder/actions` or `gh run list --limit 3` / `gh run watch`):
   - All three CI checks (`Syntax check`, `Lint check (ruff)`, `Run pytest suite`) MUST pass with exit code `0`.
   - Do **not** deploy to the Ubuntu server if CI is red or still failing.

---

## 4. Deploying Safely via `deploy.ps1` (Zero Student Disruption)

Students use `/rav-tzvi` (audio/video streaming) and `/student` throughout the day and evening seder.

### Standard Code Deployment (After Green CI)
Run from the repo root in PowerShell:
```powershell
.\deploy.ps1
```
What `deploy.ps1` does on `lessons@192.168.1.244:/home/lessons/yeshiva-recorder`:
1. `git fetch origin && git pull --ff-only origin main`
2. `./venv/bin/pip install -q -r requirements.txt`
3. `chmod +x setup_server_keepalive.sh && bash setup_server_keepalive.sh`
4. `sudo systemctl restart web.service recorder.service`
5. `systemctl is-active web.service recorder.service` (fast restart: ~2–3s; Uvicorn returns immediately and browser Range players auto-resume).

### Docs-Only / Skill-Only Sync (Zero Restart)
When only `.md` docs, `AGENTS.md`, or `.agents/skills/` changed, skip service restarts:
```bash
ssh lessons@192.168.1.244 "cd /home/lessons/yeshiva-recorder && git pull --ff-only origin main && git status -sb"
```

### Post-Deploy Smoke Checks
```bash
ssh lessons@192.168.1.244 "systemctl is-active web.service recorder.service && curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8000/rav-tzvi && git -C /home/lessons/yeshiva-recorder status -sb"
```
Expected: `active`, `active`, `200`, `## main...origin/main`.

---

## 5. Production Troubleshooting Runbook (`192.168.1.244`)

### A. `web.service` (FastAPI on port 8000)
```bash
# Service health & recent logs
systemctl status web.service --no-pager
journalctl -u web.service -n 80 --no-pager

# Check port binding & local response
ss -tlnp | grep 8000
curl -sI http://127.0.0.1:8000/login
curl -sI http://127.0.0.1:8000/rav-tzvi

# Check SQLite WAL DB health
ls -lh /home/lessons/yeshiva-recorder/data/yeshiva.db*
/home/lessons/yeshiva-recorder/venv/bin/python -c "import sqlite3; c=sqlite3.connect('/home/lessons/yeshiva-recorder/data/yeshiva.db'); print(c.execute('PRAGMA integrity_check;').fetchone(), c.execute('PRAGMA journal_mode;').fetchone())"
```

### B. `recorder.service` (Watcher + USB Daemon)
```bash
# Service health & live ingestion logs
systemctl status recorder.service --no-pager
journalctl -u recorder.service -n 100 --no-pager

# Check local staging buffer (files waiting if SMB was temporarily down)
ls -la /home/lessons/yeshiva-recorder/data/incoming/
find /home/lessons/yeshiva-recorder/data/needs_review/ -maxdepth 2 -ls
```

### C. USB Mounts & Sudoers (`yeshiva-usb-mount`)
```bash
# Inspect attached USB block devices (same command used by core/usb_ingest.py)
lsblk -b -o NAME,RM,TYPE,MOUNTPOINT,FSTYPE,TRAN,SIZE

# Check active /media/usb_* mounts and stale dirs
ls -la /media/
mount | grep '/media/usb_'

# Verify passwordless sudoers file ownership, permissions, and syntax
ls -l /etc/sudoers.d/yeshiva-usb-mount
# MUST be: -r--r----- 1 root root
sudo visudo -c
sudo -n /usr/bin/rmdir --help >/dev/null && echo "SUDOERS_OK"
```
If sudoers was ever damaged, re-run `bash setup_server_keepalive.sh` (which validates with `visudo -cf`, sets `chown root:root`, and `chmod 440`).

### D. SMB / CIFS Mounts (`mdserver` / `192.168.1.102`)
```bash
# Check active CIFS mounts and fstab entries
mount | grep cifs
grep -E 'yeshiva_share|yeshiva_upload' /etc/fstab

# Verify mounts respond quickly (without hanging)
timeout 5 ls -la /mnt/yeshiva_share/
timeout 5 ls -la "/mnt/yeshiva_share/שיעורי השבוע/"
timeout 5 ls -la /mnt/yeshiva_upload/

# Test connectivity to mdserver SMB port 445
nc -zv -w 3 192.168.1.102 445
```
If `/mnt/yeshiva_upload` or `/mnt/yeshiva_share` dropped after a Windows server reboot:
```bash
sudo mount -a
# Or re-apply soft mount config:
cd /home/lessons/yeshiva-recorder && bash setup_server_keepalive.sh
```

### E. If `git pull --ff-only origin main` Fails on Server
Never force-overwrite blindly without checking why it diverged:
```bash
cd /home/lessons/yeshiva-recorder
git status -sb
git diff --stat
```
- If untracked runtime files appeared, verify `.gitignore` covers them and clean only unintended untracked artifacts (NEVER delete `data/yeshiva.db*` or audio files in `data/`).
- If tracked files have unexpected local edits on the server, inspect `git diff` first; once confirmed safe to discard, restore from `origin/main` cleanly and never edit directly on the server again.
