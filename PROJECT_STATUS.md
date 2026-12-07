# סטטוס פרויקט — Yeshiva Recorder (ייצור פעיל)

מסמך זה משקף את מצב הייצור הנוכחי והמלא של המערכת על ענף `main` (החל מקומיט `1d58df9` והלאה). כל שלבי הליבה, ה-Web, האבטחה, ה-SQLite, פורטל הרב צבי וה-CI/CD הושלמו, אומתו ופועלים באופן רציף בשרת הישיבה.

---

## ✅ סטטוס ייצור נוכחי

- **שרת ייצור (`192.168.1.244` — `lessons`):** מסונכרן ב-Git מול `origin/main` (`git status` נקי, פריסה דרך `deploy.ps1` עם `git pull --ff-only`).
- **שירותים פעילים (`systemd`):**
  - `web.service` — `active` על פורט `8000` (`uvicorn web.server:app`, `Restart=always`, `ADMIN_PASSWORD=Audio8`).
  - `recorder.service` — `active` (`main.py`: שאיבת USB + Watcher + Watchdog, `Restart=always`).
- **חיבורי שרת קבצים (`mdserver` / `192.168.1.102`):**
  - `/mnt/yeshiva_share` (`//mdserver/שיעורי שמע`) — מעוגן עם `soft,echo_interval=10` ומנתב לתיקיית `שיעורי השבוע/<מקלט>/`.
  - `/mnt/yeshiva_upload` (`//mdserver/העלאת שיעורים`) — מעוגן עם `x-systemd.automount` וגיבוי תת-תיקייה.
- **CI ואיכות קוד:** GitHub Actions (`.github/workflows/ci.yml`) ירוק — `compileall`, `ruff`, ו-**81/81 בדיקות `pytest`** עוברות בהצלחה.
- **סביבה נקייה ורזה:** אין תלויות כבדות או שרידי Ollama ב-`main` (רשימת התלויות ב-`requirements.txt` כוללת 8 חבילות רזות בלבד).

---

## 🏆 מרכיבים שהושלמו ופועלים בייצור

### 1. צינור שאיבת USB אוטומטי והקשחת לינוקס (`core/usb_ingest.py`, `core/watcher.py`)
- זיהוי ועגינה אוטומטית בלינוקס headless דרך `lsblk -b -J`, סינון התקנים ריקים (`size <= 0`) ודיסקים ללא `FSTYPE`, ועגינה עם `sudo -n` ותמיכה מלאה בעברית (`UTF-8` / `CP862`).
- ניהול הרשאות `/etc/sudoers.d/yeshiva-usb-mount` מאומת (`visudo -cf`, בעלות `root:root`, הרשאות `0440`) ומנגנוני Backoff/Cooldown למניעת עומס ושגיאות חוזרות.
- העתקה אטומית לקובץ `.part_*`, אימות כפול (גודל + כותרות שמע + **SHA-256 מלא**), ומחיקה מהמקלט רק לאחר אימות מושלם.
- תיוג אוטומטי לתאריך עברי מדויק (`(תאריך עברי) HH.MM.ext` ללא הזזת שקיעה בברירת מחדל), זיהוי מקלטים (כולל פענוח CP862/Hex/Octal ומיפוי `מקלט מדברה` → `מקלט 2`), ארגון בתתי-תיקיות מקלטים, ומאגר גיבוי מקומי (`data/needs_review/`) המסונכרן אוטומטית לרשת.

### 2. שכבת נתונים SQLite WAL (`web/db.py`, `web/storage.py`)
- כל המצב המתמיד (`notes`, `recorder_sources`, `recorder_aliases`, `history`, `kv_meta`) עבר ל-SQLite במצב WAL (`data/yeshiva.db`) לשיתוף בטוח ונטול מירוצים בין `web.service` ל-`recorder.service`.
- מיגרציה חד-פעמית ואידמפוטנטית מקובצי JSON ישנים (ללא מחיקת הקבצים המקוריים).
- העברת תיקיות מקלטים בטוחה (`migrate_recorder_folder_on_disk`) ללא דריסת קבצים (`get_unique_filepath`) וללא מחיקת תיקיות שאינן ריקות.

### 3. שרת Web מודולרי וממשק ניהול (`web/server.py`, `web/routers/admin.py`, `web/services/`)
- פירוק שרת ה-FastAPI לארכיטקטורה מודולרית: `web/server.py` (~150 שורות חיווט + `lifespan` ללא threads בזמן `import`), ראוטרים נפרדים (`admin.py`, `rav_tzvi.py`) ושירותים ייעודיים (`streaming.py`, `locator.py`, `doc_viewer.py`).
- ממשק `/admin` מלא לאחראי השמע: צפייה בשיעורים מהמקלטים ומתיקיית ההעלאות, נגן שמע משולב עם Range 206 והמרת FFmpeg אוטומטית (מטמון 10GB), שינוי מקלט ותאריך עברי, יצירת תיקיות, סיווג מהיר לשרת הישיבה (`safe_move`), עריכה ומחיקה.
- מערכת הערות תלמידים (`/student` + `client_tools/` לתפריט קליק ימני ב-Windows) עם ניקוי אוטומטי להערות מעל 30 יום.

### 4. פורטל הרב צבי ואבטחה (`web/routers/rav_tzvi.py`, `web/auth.py`, `web/services/doc_viewer.py`)
- פורטל `/rav-tzvi` פעיל לתלמידי הישיבה: גילוי דינמי של תיקיות הזמן הנוכחי והארכיון, ניווט וחיפוש מהיר, הזרמה מוגנת (Streaming Only) עם טוקנים קצרי-מועד, וצפייה מוגנת במסמכי DOCX/DOC/TXT עם סימן מים וסינון XSS (`sanitize_html`).
- הקשחת אבטחה מלאה: אימות `_is_safe_lesson_path()` ו-`resolve_rav_tzvi_path()` לחסימת path traversal, הגבלת קצב ניסיונות התחברות לפי IP (`429`), תוקף סשן מתגלגל (12 שעות), ודרישת אימות מלאה לכל נקודות ה-Debug (`/api/debug/upload-status`, `/api/rav-tzvi/debug`).

### 5. DevOps, CI ותיעוד מגן-רגרסיות
- צינור CI מלא ב-GitHub Actions (`.github/workflows/ci.yml`) עם 81 בדיקות `pytest` מבודדות.
- אכיפת סיומות שורות ב-`.gitattributes` ונרמול מלא של המאגר.
- סקריפט פריסה אחיד (`deploy.ps1`) + סקריפט הקשחה (`setup_server_keepalive.sh`).
- מעקות בטיחות ו-Runbook פיתוח מובנים במאגר: `AGENTS.md` ו-`.agents/skills/yeshiva-recorder-dev/SKILL.md`.

---

## 🔄 תחזוקה שוטפת (Ongoing Operations)

אין פריטי תשתית פתוחים או שרידים לא-גמורים. כל שינוי עתידי יתבצע אך ורק לפי הכללים ב-`AGENTS.md` וב-`.agents/skills/yeshiva-recorder-dev/SKILL.md`:
1. כתיבת שינוי + בדיקת `pytest` תואמת.
2. דחיפה ל-`origin/main` ואימות ש-GitHub Actions CI ירוק.
3. פריסה לשרת ה-Ubuntu באמצעות `.\deploy.ps1` (או `git pull --ff-only origin main` לשינויי תיעוד בלבד).
