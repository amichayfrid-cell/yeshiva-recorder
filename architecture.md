# מסמך ארכיטקטורה — Yeshiva Recorder

מסמך זה מתעד את הארכיטקטורה המודולרית העדכנית של מערכת שאיבת, מיון והזרמת שיעורי הישיבה בענף הראשי (`main`).

---

## 🎯 סקירה כללית וטופולוגיה

המערכת מורכבת משני שירותי `systemd` עצמאיים הפועלים על שרת Ubuntu (`192.168.1.244`, משתמש `lessons`, ספרייה `/home/lessons/yeshiva-recorder`) ומחוברים לשרת הקבצים המרכזי של הישיבה (`mdserver` / `192.168.1.102`) באמצעות שתי עגינות SMB/CIFS:

```
┌───────────────────────────────────────────────────────────────────────────┐
│                   Ubuntu Production Server (192.168.1.244)                │
│                                                                           │
│  ┌────────────────────────────────┐   ┌────────────────────────────────┐  │
│  │       recorder.service         │   │          web.service           │  │
│  │           (main.py)            │   │  uvicorn web.server:app :8000  │  │
│  │                                │   │                                │  │
│  │  • core/usb_ingest.py (thread) │   │  • web/server.py (lifespan)    │  │
│  │  • core/watcher.py (loop)      │   │  • web/routers/admin.py        │  │
│  │  • core/hebrew_date.py         │   │  • web/routers/rav_tzvi.py     │  │
│  │  • core/file_manager.py        │   │  • web/services/{streaming,    │  │
│  └───────────────┬────────────────┘   │      locator, doc_viewer}.py   │  │
│                  │                    │  • web/auth.py + storage.py    │  │
│                  └──────────┬─────────┴───────────────┬────────────────┘  │
│                             ▼                         │                   │
│                  ┌───────────────────────┐            │                   │
│                  │  data/yeshiva.db      │◄───────────┘                   │
│                  │  (SQLite WAL mode)    │                                │
│                  │  • notes              │                                │
│                  │  • recorder_sources   │                                │
│                  │  • recorder_aliases   │                                │
│                  │  • history / kv_meta  │                                │
│                  └───────────────────────┘                                │
└─────────────────────────────┬─────────────────────────────────────────────┘
                              │ CIFS / SMB (soft, echo_interval=10)
                              ▼
┌───────────────────────────────────────────────────────────────────────────┐
│                 Windows File Server — mdserver (192.168.1.102)            │
│  • /mnt/yeshiva_share  ← //mdserver/שיעורי שמע  (יעד: שיעורי השבוע)       │
│  • /mnt/yeshiva_upload ← //mdserver/העלאת שיעורים                         │
└───────────────────────────────────────────────────────────────────────────┘
```

---

## 📂 מבנה התיקיות והקבצים

```text
yeshiva-recorder/
├── AGENTS.md                        # כללי בטיחות ומעקות פיתוח (נטען אוטומטית ע"י סוכנים)
├── README.md                        # מדריך מהיר, טופולוגיה ונהלי עבודה
├── architecture.md                  # מסמך זה — ארכיטקטורה וזרימת נתונים
├── PROJECT_STATUS.md                # תמונת מצב ייצור עדכנית
├── DEPLOYMENT_GUIDE.md              # מדריך הקמה ופריסה
├── SERVER_FOLDER_STRUCTURE.md       # היררכיית תיקיות הרבנים והספרים בשרת הישיבה
├── .agents/skills/yeshiva-recorder-dev/SKILL.md  # Runbook פיתוח, בדיקות, פריסה ותקלות
├── .github/workflows/ci.yml         # צינור CI: compileall + ruff + pytest
├── .gitattributes                   # אכיפת LF לקוד/לינוקס ו-CRLF לסקריפטי Windows
├── config.py                        # נתיבים, עגינות SMB וסט סיומות מדיה
├── main.py                          # נקודת כניסה לשירות recorder.service
├── requirements.txt                 # תלויות Python רזות (ללא Ollama / מודלי AI כבדים)
├── deploy.ps1                       # פריסה מבוססת Git (git pull --ff-only)
├── setup_server_keepalive.sh        # הקשחת שרת, שירותי systemd, sudoers USB, swap ו-SMB
├── setup_smb_mount.sh               # הגדרה ראשונית של עגינת SMB המרכזית
├── web.service / recorder.service   # הגדרות systemd עם Restart=always
├── core/
│   ├── usb_ingest.py                # עגינת USB אוטומטית (lsblk), אימות SHA-256 ומחיקה מבוקרת
│   ├── watcher.py                   # האזנה ל-incoming, מתן שמות עבריים, סנכרון רשת ו-Watchdog
│   ├── hebrew_date.py               # חילוץ תאריך/שעה אותנטיים והמרה ללוח העברי (pyluach)
│   └── file_manager.py              # SHA-256, שמות ייחודיים, safe_move, ID3 והיסטוריה
├── web/
│   ├── server.py                    # חיווט FastAPI רזה (~150 שורות) + lifespan + פרוקסי תאימות
│   ├── auth.py                      # סשנים (TTL מתגלגל 12 שעות), Rate Limit ו-_is_safe_lesson_path
│   ├── db.py                        # שכבת SQLite WAL (data/yeshiva.db) ומיגרציה מ-JSON ישן
│   ├── storage.py                   # ניהול הערות, מקלטים, מיגרציית תיקיות וסייר/חיפוש תיקיות
│   ├── services/
│   │   ├── streaming.py             # SafeGZipMiddleware, HTTP Range 206/416 ו-FFmpeg cache
│   │   ├── locator.py               # איתור קבצים <20ms חוצה-SMB עם התאמת עברית גמישה
│   │   └── doc_viewer.py            # צפייה מוגנת במסמכי DOCX/DOC/TXT עם sanitize_html
│   ├── routers/
│   │   ├── admin.py                 # ממשק ניהול, הערות תלמידים, מיון/עריכה ו-debug מוגן
│   │   └── rav_tzvi.py              # פורטל הרב צבי: טוקנים, עיון, חיפוש, מסמכים והזרמה
│   ├── templates/                   # admin.html, login.html, student.html
│   └── static/                      # app.js, style.css, rav_tzvi.{html,js,css}, security_guard.js
├── client_tools/                    # כלי התקנה לתפריט קליק ימני ב-Windows (הערות תלמידים)
└── tests/                           # 81 בדיקות pytest (7 קבצים) + בידוד מלא ב-conftest.py
```

---

## ⚙️ פירוט מודולים וזרימות עבודה

### 1. צינור שאיבה מ-USB (`core/usb_ingest.py`)
1. **זיהוי ועגינה אוטומטית בלינוקס (`auto_mount_linux_usb`):**
   - מריץ `lsblk -b -J -o NAME,RM,TYPE,MOUNTPOINT,FSTYPE,TRAN,SIZE`.
   - מסנן התקנים ריקים (`size_bytes <= 0`) ודיסקים ללא מערכת קבצים (`TYPE == "disk"` ללא `FSTYPE`) כדי למנוע שגיאות חוזרות.
   - מעגן ל-`/media/usb_<dev>` באמצעות `sudo -n` (ללא חסימה אינטראקטיבית), עם קידוד עברי (`umask=000,iocharset=utf8,codepage=862`) וגיבוי exFAT/NTFS, ותחת מנגנון `_MOUNT_FAILURE_BACKOFF` (60 שניות).
   - מנקה נקודות עגינה יתומות ב-`_cleanup_stale_usb_mounts()` עם `_STALE_CLEANUP_COOLDOWN` (300 שניות).
   - `get_removable_mounts()` מחריג תמיד עגינות רשת (`cifs`, `smb`, `smb3`, `nfs` ו-`NETWORK_MOUNT_POINT`).
2. **זיהוי שם מקלט (`get_drive_label`):**
   בודק לפי סדר עדיפויות: קובץ זיהוי בשורש הכונן (`recorder.txt`, `מקלט 4.txt` וכו') → תווית מערכת קבצים (`findmnt`/`lsblk`/`blkid`/`/dev/disk/by-label` או `vol` ב-Windows) → שם נקודת עגינה → מיפוי אות מחיצה.
3. **העתקה מאומתת ומחיקה בטוחה (`copy_and_verify_from_usb`):**
   - מסנן קבצים לפי `config.USB_AUDIO_EXTENSIONS` בלבד.
   - מעתיק במנות של 1MB לקובץ זמני נסתר `.part_*` באותה תיקייה + `os.fsync()`.
   - מבצע בדיקת שלמות כפולה: `verify_audio_integrity()` (גודל מדויק + Magic Bytes + `mutagen`) **והשוואת `calculate_sha256` מלאה בין המקור להעתק**.
   - מקדם אטומית עם `os.replace()` לנתיב ייחודי (`get_unique_filepath`), שומר שיוך מקלט ב-SQLite וב-ID3 (`TXXX:recorder`) ומשחזר את חותמת הזמן המקורית.
   - מוחק את קובץ המקור מהמקלט **אך ורק** לאחר הצלחת האימות המלא + `os.sync()`. במקרה תקלה — מתבצע Rollback וניקוי קובץ ה-`.part`.

### 2. מנוע הניתוב והסנכרון (`core/watcher.py`, `core/hebrew_date.py`, `core/file_manager.py`)
- `start_watching()` מפעיל את `start_usb_daemon` ב-thread רקע ומשגיח עליו (Watchdog שמפעיל אותו מחדש אם קרס).
- `process_single_audio_file()` מחלץ את זמן ההקלטה האמיתי (`extract_recording_datetime`: שם קובץ → כותרת חומרה של Sony ICD ב-4KB הראשונים → שעה בשם + `stat` → `st_mtime` → מטא-דאטה), מחשב תאריך עברי (`get_hebrew_date_str(..., check_sunset=False)` כך שסדר ערב נשאר באותו יום עד חצות), ויוצר שם תקני `(תאריך עברי) HH.MM.ext`.
- מעביר את הקובץ לתיקיית המקלט תחת היעד הפעיל (`/mnt/yeshiva_share/שיעורי השבוע/<מקלט>/` או מאגר הגיבוי המקומי `data/needs_review/<מקלט>/` אם הרשת מנותקת) באמצעות `safe_move()` (שלב `.tmp_*` + בדיקת גודל + החלפה אטומית).
- `sync_local_staging_to_network()` מזרים אוטומטית קבצים מ-`data/needs_review/` לשרת הקבצים ברגע שה-SMB זמין.
- `record_history()` כותב ל-SQLite WAL (טבלת `history`, עד `MAX_HISTORY_ENTRIES = 500`), שומר עותק JSON אטומי תואם-לאחור (`data/history.json`), ומעדכן דוח Excel בעברית (`data/processing_report.csv` עם UTF-8 BOM).

### 3. שכבת המצב והנתונים (`web/db.py`, `web/storage.py`)
- **SQLite במצב WAL (`data/yeshiva.db`):** מוגדר עם `PRAGMA journal_mode=WAL`, `synchronous=NORMAL`, `busy_timeout=5000` ומנעול `_DB_LOCK`. מאפשר גישה מקבילית בטוחה בין `web.service` ל-`recorder.service` ללא שחיתות קבצי JSON.
- **טבלאות:** `kv_meta`, `notes` (עם אינדקס `idx_notes_filename_status`), `recorder_sources`, `recorder_aliases`, `history`.
- **מיגרציה אידמפוטנטית:** `migrate_legacy_json_if_needed()` מייבאת חד-פעמית קובצי JSON ישנים אם הטבלה ריקה ולעולם אינה מוחקת אותם.
- **ניהול תיקיות וכינויים (`web/storage.py`):**
  - מפענח שמות מקלטים פגומים (CP862 / Hex / Octal) ומיישם כינויי ברירת מחדל (`מקלט מדברה` → `מקלט 2`) תוך מניעת לולאות כינויים.
  - `migrate_recorder_folder_on_disk()` מעביר קבצים בזהירות דרך `get_unique_filepath()` ומוחק תיקייה ישנה (`rmdir`) **רק אם היא ריקה לחלוטין**.
  - סייר התיקיות (`list_direct_subfolders`) ומטמון העץ (`start_folder_cache_prewarm` המופעל מ-`lifespan`, לא בזמן `import`) מספקים חיפוש תיקיות מיידי על פני אלפי תיקיות SMB.

### 4. שרת ה-Web, אבטחה, הזרמה וצפייה במסמכים (`web/`)
- **חיווט רזה (`web/server.py`):** ~150 שורות בלבד — אתחול `FastAPI(lifespan=lifespan)`, `SafeGZipMiddleware`, `Cache-Control` לקבצים סטטיים, חיבור `admin.router` ו-`rav_tzvi.router`, ופרוקסי `_ServerModule` לתאימות לאחור של סמלים בבדיקות.
- **אבטחה (`web/auth.py`):**
  - סשנים מאובטחים בעוגיית `HttpOnly` (`yeshiva_session`) עם תוקף מתגלגל של 12 שעות וסיסמת מנהל מקונפגת (`ADMIN_PASSWORD`, ברירת מחדל מכוונת `Audio8`).
  - הגבלת קצב ניסיונות כניסה לפי IP (10 כישלונות בחלון של 5 דקות → `429`).
  - אימות גבולות נתיב: `_is_safe_lesson_path()` לכל פעולות הקבצים באדמין, `resolve_rav_tzvi_path()` בפורטל הרב צבי (חסימת `..` ובריחות symlink), והגנת `is_authenticated()` על כל נקודות ה-API וה-Debug (`/api/debug/upload-status`, `/api/rav-tzvi/debug`).
- **הזרמת מדיה (`web/services/streaming.py`):**
  - `SafeGZipMiddleware` מחריג `/api/audio` ו-`/api/rav-tzvi/stream` כדי לשמור על תאימות מלאה ל-HTTP Range requests בנגני HTML5.
  - הזרמה ישירה בחלקים של 128KB עם תמיכה מלאה ב-`200` / `206 Partial Content` / `416` עבור MP3, WAV, M4A, MP4, AAC, OGG, WEBM, MKV, MOV.
  - המרה אוטומטית ברקע באמצעות `ffmpeg` ל-MP3 192kbps (עם שלב fallback לקבצים פגומים) עבור WMA/AMR/AIFF/FLAC/OPUS ועוד, עם מטמון מתמיד ב-`data/transcoded_cache/` המוגבל אוטומטית ל-10GB.
- **איתור קבצים (`web/services/locator.py`):** תרגום נתיבי UNC (`\\mdserver\...`) וכוננים ממופים (`Z:\...`) לנתיבי עגינה בלינוקס והתאמת עברית גמישה (NFC, גרש/גרשיים, מספרי רצועה) בפחות מ-20ms.
- **צפייה מוגנת במסמכים (`web/services/doc_viewer.py`):** המרת `.docx` (`mammoth` עם גיבוי XML מובנה), `.doc`/`.rtf` (`soffice` headless עם גיבוי UTF-16LE/CP1255) ו-`.txt` לעמוד קריאה בלבד עם סימן מים וחסימות העתקה/הדפסה. כל פלט HTML מסונן דרך `sanitize_html()` לחסימת XSS (`<script>`, `<iframe>`, `<object>`, `<embed>`, מאזיני `on*`, וכתובות `javascript:`/`vbscript:`/`data:text/html`).

---

## 🧪 איכות קוד ו-CI/CD

- **CI אוטומטי (`.github/workflows/ci.yml`):** רץ בכל `push` ו-`pull_request` ל-`main` על Python 3.12 ומאמת:
  1. `python -m compileall -q config.py main.py core web`
  2. `ruff check --select E9,F63,F7,F82 config.py main.py core web`
  3. `pytest -v` (81 בדיקות מבודדות לחלוטין ב-`tests/`).
- **פריסה מבוקרת (`deploy.ps1`):** מסנכרנת את השרת ב-`git pull --ff-only origin main`, מעדכנת תלויות, מריצה `setup_server_keepalive.sh` (כולל ולידציית `visudo -cf`, בעלות `root:root` והרשאות `0440` ל-`/etc/sudoers.d/yeshiva-usb-mount`), ומאתחלת את `web.service` ו-`recorder.service`.
