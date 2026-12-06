# 🎙️ Yeshiva Recorder — מערכת שאיבה, מיון והזרמת שיעורי הישיבה

מערכת ייצור מודולרית לשאיבה אוטומטית ממקלטי שמע (USB), חילוץ תאריכים עבריים אותנטיים, מיון וסיווג דרך ממשק ניהול Web, קבלת הערות תלמידים, והזרמה מוגנת (Streaming Only) של שיעורי ומסמכי מו"ר הרב צבי קוסטינר שליט"א.

---

## 🏗️ טופולוגיית ייצור

| רכיב | כתובת / נתיב | תפקיד |
| :--- | :--- | :--- |
| **שרת Ubuntu (ייצור)** | `192.168.1.244` (משתמש `lessons`, נתיב `/home/lessons/yeshiva-recorder`) | מריץ `web.service` (FastAPI על פורט `8000`) ו-`recorder.service` (שאיבת USB + Watcher), מסונכרן ב-Git מול `origin/main`. |
| **שרת קבצים Windows** | `192.168.1.102` (`mdserver`) | מאחסן את ארכיון השיעורים ותור ההעלאות; מעוגן בשרת ה-Ubuntu דרך SMB ב-`/mnt/yeshiva_share` (`//mdserver/שיעורי שמע`) וב-`/mnt/yeshiva_upload` (`//mdserver/העלאת שיעורים`). |
| **מסד נתונים מקומי** | `data/yeshiva.db` (SQLite WAL) | מקור האמת היחיד למצב מתמיד: הערות תלמידים (`notes`), מיפוי מקלטים (`recorder_sources`), כינויי מקלטים (`recorder_aliases`) והיסטוריית עיבוד (`history`). |

---

## 📂 מבנה הפרויקט

- **`config.py`** — הגדרות מרכזיות: נתיבי עבודה מקומיים, עגינות SMB (`is_path_mounted`, `is_network_share_mounted`, `get_final_target_dir`, `get_upload_dirs`) וסט סיומות המדיה (`USB_AUDIO_EXTENSIONS`, `SUPPORTED_MEDIA_EXTENSIONS`).
- **`main.py`** — נקודת הכניסה של `recorder.service` (`--watch` כברירת מחדל, `--scan` לסריקה חד-פעמית, או עיבוד קובץ בודד).
- **`core/`** — מנוע השאיבה והעיבוד:
  - `usb_ingest.py` — זיהוי ועגינת USB אוטומטית בלינוקס (`lsblk`, `sudo -n` עם backoff), אימות SHA-256 + כותרות שמע, מחיקה מהמקלט רק לאחר אימות מלא.
  - `watcher.py` — האזנה ל-`data/incoming/`, מתן שם `(תאריך עברי) HH.MM.ext`, סידור בתיקיות מקלטים, סנכרון אוטומטי מ-`data/needs_review/` לרשת והפעלה מחדש של thread השאיבה במקרה תקלה.
  - `hebrew_date.py` — חילוץ זמן הקלטה אותנטי (שם קובץ, חומרת Sony ICD, `stat`, מטא-דאטה) והמרה לתאריך עברי באמצעות `pyluach`.
  - `file_manager.py` — `calculate_sha256`, `get_unique_filepath`, `safe_move` חוצה-מערכות-קבצים, תגיות ID3 ורישום היסטוריה ל-SQLite + `history.json` + CSV.
- **`web/`** — שרת FastAPI מודולרי:
  - `server.py` — חיווט רזה (~150 שורות): `FastAPI` + `lifespan` (טעינה מוקדמת של עץ התיקיות), `SafeGZipMiddleware`, הרכבת ראוטרים ופרוקסי תאימות לאחור.
  - `auth.py` — ניהול סשנים (`yeshiva_session`, תוקף מתגלגל של 12 שעות), הגבלת ניסיונות התחברות לפי IP, ובדיקת גבולות נתיב `_is_safe_lesson_path()`.
  - `db.py` — שכבת SQLite במצב WAL (`data/yeshiva.db`) עם מיגרציה חד-פעמית ואידמפוטנטית מקובצי JSON ישנים.
  - `storage.py` — לוגיקת הערות תלמידים (מחיקה אוטומטית אחרי 30 יום), נירמול שמות וכינויי מקלטים, העברת תיקיות בטוחה וסייר/חיפוש תיקיות מואץ.
  - `services/` — `streaming.py` (Range 206/416 והמרת FFmpeg ל-MP3 עם מטמון 10GB), `locator.py` (איתור מהיר חוצה-SMB עם התאמת עברית גמישה), `doc_viewer.py` (צפייה מוגנת במסמכי DOCX/DOC/TXT עם `sanitize_html`).
  - `routers/` — `admin.py` (ממשק ניהול `/admin`, הערות `/student`, סיווג, עריכה, מחיקה ו-`/api/debug/upload-status`) ו-`rav_tzvi.py` (פורטל `/rav-tzvi` עם טוקנים קצרי-מועד, עיון, חיפוש, צפייה במסמכים והזרמה מוגנת).
  - `static/` ו-`templates/` — ממשקי `admin`, `login`, `student` ו-`rav-tzvi`.
- **`client_tools/`** — סקריפטי התקנה ל-Windows להוספת אפשרות "דווח הערה" בתפריט קליק ימני במחשבי התלמידים.
- **`tests/`** — 81 בדיקות אוטומטיות ב-`pytest` (ב-7 קובצי בדיקה) עם בידוד מלא ב-`conftest.py` (תיקייה זמנית + SQLite נפרד + איפוס מטמונים לכל בדיקה).
- **תפעול ו-CI:** `deploy.ps1`, `setup_server_keepalive.sh`, `setup_smb_mount.sh`, `web.service`, `recorder.service`, `.github/workflows/ci.yml`, `.gitattributes`.

---

## 🌐 נקודות קצה עיקריות

| כתובת | קהל יעד | תיאור |
| :--- | :--- | :--- |
| `http://192.168.1.244:8000/admin` | אחראי שמע (מוגן בסיסמה) | מיון שיעורים מהמקלטים ומתיקיית ההעלאות, עריכה, יצירת תיקיות וטיפול בהערות תלמידים. |
| `http://192.168.1.244:8000/rav-tzvi` | תלמידי הישיבה | פורטל האזנה וצפייה מוגנת (Streaming Only) בשיעורי ומסמכי מו"ר הרב צבי קוסטינר שליט"א. |
| `http://192.168.1.244:8000/student` | תלמידי הישיבה | טופס דיווח הערות ותקלות על קובץ שיעור (נפתח גם מקליק ימני ב-Windows). |

---

## 🧪 הרצת בדיקות ואימות מקומי

```bash
pip install -r requirements.txt pytest httpx ruff
python -m compileall -q config.py main.py core web
ruff check --select E9,F63,F7,F82 config.py main.py core web
pytest -v
```

---

## 🚀 נהלי עבודה ופריסה

1. **`main` הוא מקור האמת היחיד** — אין לבצע `git push --force` על `main` ואין לערוך קוד ישירות על שרת ה-Ubuntu.
2. **בדיקת CI חובה לפני פריסה** — כל דחיפה ל-`main` מפעילה את GitHub Actions (`.github/workflows/ci.yml`: `compileall`, `ruff`, `pytest`). פורסים לשרת רק לאחר שה-CI ירוק.
3. **פריסה אך ורק דרך `deploy.ps1`:**
   ```powershell
   .\deploy.ps1
   ```
   הסקריפט מבצע `git pull --ff-only origin main`, מתקין תלויות, מריץ `setup_server_keepalive.sh` ומאתחל בצורה מבוקרת את `web.service` ו-`recorder.service`.
4. **סיומות שורות (`.gitattributes`):** LF לקובצי קוד/לינוקס/תיעוד (`.py`, `.sh`, `.service`, `.js`, `.css`, `.html`, `.md`, `.yml`), ו-CRLF לסקריפטי Windows (`.bat`, `.ps1`, `.reg`, `.url`).
5. **סודות וסיסמאות:** לעולם אין לשמור סיסמאות SSH, פרטי SMB או קובצי `.env` במאגר.

---

## 📚 תיעוד נוסף

- [ארכיטקטורת המערכת](architecture.md)
- [כללי אבטחה, פיתוח ומעקות בטיחות לסוכנים ומפתחים (AGENTS.md)](AGENTS.md)
- [סטטוס הפרויקט בייצור](PROJECT_STATUS.md)
- [מדריך פריסה](DEPLOYMENT_GUIDE.md)
- [מבנה התיקיות בשרת](SERVER_FOLDER_STRUCTURE.md)
- [Runbook פיתוח ותפעול (Skill)](.agents/skills/yeshiva-recorder-dev/SKILL.md)
