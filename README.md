# 🎙️ Yeshiva Recorder — מערכת שאיבה, מיון והזרמת שיעורי הישיבה

מערכת לשאיבה אוטומטית ממקלטי שמע (USB), תיוג תאריכים עבריים, מיון וסיווג דרך ממשק ניהול Web, והזרמה מוגנת של שיעורי מו"ר הרב צבי קוסטינר שליט"א.

## מבנה הפרויקט

- `main.py` — נקודת הכניסה לשירות השאיבה וההאזנה (`recorder.service`)
- `config.py` — הגדרות מרכזיות (נתיבים, עגינות SMB, סיומות מדיה)
- `core/` — מודולי הליבה (`usb_ingest.py`, `watcher.py`, `hebrew_date.py`, `file_manager.py`)
- `web/` — שרת FastAPI (`server.py`, `storage.py`), תבניות HTML וקבצי סטטיק (`admin`, `student`, `rav-tzvi`)
- `client_tools/` — כלי התקנה לתפריט קליק ימני במחשבי הישיבה להערות תלמידים
- `tests/` — חבילת בדיקות אוטומטיות (`pytest`)

## הרצת בדיקות מקומית

```bash
pip install -r requirements.txt pytest httpx
pytest -v
```

## נהלי עבודה ב-Git (למניעת התנגשויות ודריסות)

1. **ענף `main` הוא מקור האמת היחיד** — אין לבצע `git push --force` על `main`.
2. **עבודה על פיצ'רים ותיקונים:** פותחים ענף נפרד (`git checkout -b fix/...` או `feat/...`), מוודאים ש-CI (`pytest`) עובר בירוק, וממזגים ל-`main` דרך Pull Request.
3. **סנכרון לפני עבודה:** מתחילים תמיד ב-`git pull origin main`.
4. **סודות וסיסמאות:** לא שומרים סיסמאות או קבצי `.env` בתוך המאגר.

## תיעוד נוסף

- [ארכיטקטורה](architecture.md)
- [מדריך פריסה](DEPLOYMENT_GUIDE.md)
- [מבנה התיקיות בשרת](SERVER_FOLDER_STRUCTURE.md)
- [סטטוס הפרויקט](PROJECT_STATUS.md)
