# לוח העלאות (social-publisher)

מערכת פרטית לתזמון ופרסום פוסטים לעמודי פייסבוק, חשבונות אינסטגרם וערוצי יוטיוב.

דף הבית (`/`) הוא האתר הציבורי של נתנאל חורי. הלוח עצמו נמצא ב-`/studio` ונפתח רק אחרי כניסה עם חשבון ה-Google של הבעלים.

- שרת אחד (FastAPI) עם SQLite על volume ב-`/data`.
- מתזמן פנימי בודק כל 20 שניות אילו פוסטים הגיע זמנם ומפרסם אותם דרך ה-API הרשמי של Meta ושל YouTube.
- קובצי מדיה נמחקים מהשרת אחרי שהפוסט עלה לכל היעדים.

## הרצה מקומית

    python -m venv .venv && .venv/bin/pip install -r requirements.txt
    DATA_DIR=./data .venv/bin/uvicorn app.main:app --port 8080

## בדיקות

    .venv/bin/uvicorn tests.mock_api:app --port 9001 &
    # להריץ את האפליקציה עם משתני הסביבה שבראש tests/run_flow.py, ואז:
    .venv/bin/python tests/run_flow.py

## משתני סביבה

| משתנה | ברירת מחדל | תיאור |
|---|---|---|
| `DATA_DIR` | `/data` (ב-Docker) | מסד הנתונים והמדיה |
| `PUBLIC_URL` | לפי `RAILWAY_PUBLIC_DOMAIN` | הכתובת הציבורית של השירות |
| `GRAPH_VERSION` | `v25.0` | גרסת Graph API של Meta |
| `APP_TZ` | `Asia/Jerusalem` | אזור הזמן של שעות התזמון |
| `OWNER_EMAIL` | ריק | חשבון ה-Google היחיד שמורשה להיכנס ללוח (`/studio`). בלי ערך, כניסה עם Google כבויה |
| `MAX_UPLOAD_MB` | `1024` | גודל קובץ מרבי |

פרטי האפליקציות של Meta ו-Google מוזנים בלשונית "הגדרות" בממשק, לא כמשתני סביבה.

## מחבר ל-Claude (MCP)

בלשונית "הגדרות" יוצרים כתובת מחבר (`/mcp/<סוד>`) ומוסיפים אותה ב-Claude כמחבר מותאם אישית.
הכלים: `list_channels`, `schedule_post`, `get_post_status`, `list_posts`, `cancel_post`.
בדיקה: `tests/run_mcp.py` (דורש את חבילת `mcp` בסביבה נפרדת).
