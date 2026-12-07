import asyncio
import hashlib
import hmac
import ipaddress
import json
import logging
import os
import re
import secrets
import shutil
import socket
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlencode, urlparse
from zoneinfo import ZoneInfo

import httpx
from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from PIL import Image, ImageOps
from starlette.middleware.sessions import SessionMiddleware

from . import db, publishers, scheduler

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
# httpx logs full request URLs, which include access tokens - keep those out of the logs.
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("app")

TZ = ZoneInfo(os.environ.get("APP_TZ", "Asia/Jerusalem"))
STATIC = Path(__file__).parent / "static"
MAX_BYTES = int(os.environ.get("MAX_UPLOAD_MB", "1024")) * 1024 * 1024
FB_DIALOG = os.environ.get("FB_DIALOG_URL", f"https://www.facebook.com/{publishers.GRAPH_VERSION}/dialog/oauth")
GOOGLE_AUTH = os.environ.get("GOOGLE_AUTH_URL", "https://accounts.google.com/o/oauth2/v2/auth")
YT_API = os.environ.get("YT_API_BASE", "https://www.googleapis.com/youtube/v3")
META_SCOPES = os.environ.get(
    "META_SCOPES",
    "pages_show_list,pages_read_engagement,pages_manage_posts,instagram_basic,instagram_content_publish,business_management",
)
GOOGLE_SCOPES = "https://www.googleapis.com/auth/youtube.upload https://www.googleapis.com/auth/youtube.readonly"
IMAGE_EXT = {".jpg", ".jpeg", ".png", ".webp", ".heic", ".bmp", ".gif"}
VIDEO_EXT = {".mp4", ".mov", ".m4v", ".webm"}


def public_url() -> str:
    if os.environ.get("PUBLIC_URL"):
        return os.environ["PUBLIC_URL"].rstrip("/")
    if os.environ.get("RAILWAY_PUBLIC_DOMAIN"):
        return "https://" + os.environ["RAILWAY_PUBLIC_DOMAIN"]
    return "http://localhost:8080"


def secret_key() -> str:
    key = db.get_setting("secret_key")
    if not key:
        key = secrets.token_urlsafe(48)
        db.set_setting("secret_key", key)
    return key


@asynccontextmanager
async def lifespan(_app):
    scheduler.public_url = public_url()
    task = asyncio.create_task(scheduler.run(float(os.environ.get("TICK_SECONDS", "20"))))
    yield
    task.cancel()


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
app.add_middleware(
    SessionMiddleware,
    secret_key=secret_key(),
    max_age=60 * 60 * 24 * 30,
    same_site="lax",
    https_only=public_url().startswith("https://"),
)

# ------------------------------------------------------------------- auth


def _hash(password: str, salt: str) -> str:
    return hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), 200_000).hex()


def require_login(request: Request) -> None:
    if not request.session.get("ok"):
        raise HTTPException(401, "לא מחובר")


@app.get("/api/state")
def state(request: Request):
    return {
        "setup_needed": not db.get_setting("password_hash"),
        "logged_in": bool(request.session.get("ok")),
    }


@app.post("/api/setup")
async def setup(request: Request):
    if db.get_setting("password_hash"):
        raise HTTPException(403, "כבר הוגדרה סיסמה")
    password = (await request.json()).get("password", "")
    if len(password) < 8:
        raise HTTPException(400, "הסיסמה צריכה להיות באורך 8 תווים לפחות")
    salt = secrets.token_hex(16)
    db.set_setting("password_salt", salt)
    db.set_setting("password_hash", _hash(password, salt))
    request.session["ok"] = True
    return {"ok": True}


@app.post("/api/login")
async def login(request: Request):
    password = (await request.json()).get("password", "")
    stored = db.get_setting("password_hash")
    if not stored or not hmac.compare_digest(_hash(password, db.get_setting("password_salt")), stored):
        await asyncio.sleep(1.5)
        raise HTTPException(401, "סיסמה שגויה")
    request.session["ok"] = True
    return {"ok": True}


@app.post("/api/logout")
def logout(request: Request):
    request.session.clear()
    return {"ok": True}


# --------------------------------------------------------------- settings

SECRET_KEYS = ("meta_app_secret", "google_client_secret")
PLAIN_KEYS = ("meta_app_id", "google_client_id")


@app.get("/api/settings")
def get_settings(request: Request):
    require_login(request)
    out = {k: db.get_setting(k) for k in PLAIN_KEYS}
    out.update({k + "_set": bool(db.get_setting(k)) for k in SECRET_KEYS})
    out["public_url"] = public_url()
    out["meta_redirect"] = public_url() + "/auth/meta/callback"
    out["google_redirect"] = public_url() + "/auth/google/callback"
    out["privacy_url"] = public_url() + "/privacy"
    out["terms_url"] = public_url() + "/terms"
    return out


@app.post("/api/settings")
async def save_settings(request: Request):
    require_login(request)
    body = await request.json()
    for k in PLAIN_KEYS + SECRET_KEYS:
        v = (body.get(k) or "").strip()
        if v:
            db.set_setting(k, v)
    return {"ok": True}


# --------------------------------------------------------------- accounts


@app.get("/api/accounts")
def accounts(request: Request):
    require_login(request)
    return db.q("SELECT id, platform, external_id, name, brand, created_at FROM accounts ORDER BY brand, platform")


@app.patch("/api/accounts/{account_id}")
async def rename_brand(account_id: int, request: Request):
    require_login(request)
    brand = ((await request.json()).get("brand") or "").strip()
    if not brand:
        raise HTTPException(400, "שם מותג ריק")
    db.ex("UPDATE accounts SET brand=? WHERE id=?", (brand, account_id))
    return {"ok": True}


@app.delete("/api/accounts/{account_id}")
def delete_account(account_id: int, request: Request):
    require_login(request)
    db.ex("DELETE FROM accounts WHERE id=?", (account_id,))
    return {"ok": True}


# ------------------------------------------------------------- Meta OAuth


def _back(msg: str, ok: bool = False) -> RedirectResponse:
    return RedirectResponse("/?" + urlencode({"tab": "accounts", "ok" if ok else "err": msg}), 302)


@app.get("/auth/meta/start")
def meta_start(request: Request):
    require_login(request)
    if not (db.get_setting("meta_app_id") and db.get_setting("meta_app_secret")):
        return _back("חסרים App ID ו-App Secret של Meta בהגדרות")
    st = secrets.token_urlsafe(24)
    request.session["meta_state"] = st
    qs = urlencode(
        {
            "client_id": db.get_setting("meta_app_id"),
            "redirect_uri": public_url() + "/auth/meta/callback",
            "state": st,
            "scope": META_SCOPES,
            "response_type": "code",
        }
    )
    return RedirectResponse(f"{FB_DIALOG}?{qs}", 302)


@app.get("/auth/meta/callback")
async def meta_callback(request: Request, code: str = "", state: str = "", error_description: str = ""):
    require_login(request)
    if error_description or not code:
        return _back("Meta: " + (error_description or "לא התקבל קוד"))
    if not state or state != request.session.pop("meta_state", None):
        return _back("Meta: בקשה לא תקפה, נסה שוב")
    app_id, app_secret = db.get_setting("meta_app_id"), db.get_setting("meta_app_secret")
    try:
        async with httpx.AsyncClient(timeout=60) as c:
            r = await c.get(
                f"{publishers.GRAPH}/oauth/access_token",
                params={
                    "client_id": app_id,
                    "client_secret": app_secret,
                    "redirect_uri": public_url() + "/auth/meta/callback",
                    "code": code,
                },
            )
            short = publishers._check(r, "Meta")["access_token"]
            r = await c.get(
                f"{publishers.GRAPH}/oauth/access_token",
                params={
                    "grant_type": "fb_exchange_token",
                    "client_id": app_id,
                    "client_secret": app_secret,
                    "fb_exchange_token": short,
                },
            )
            long_token = publishers._check(r, "Meta")["access_token"]
            pages, url = [], f"{publishers.GRAPH}/me/accounts"
            params = {
                "fields": "id,name,access_token,instagram_business_account{id,username}",
                "limit": "100",
                "access_token": long_token,
            }
            while url:
                d = publishers._check(await c.get(url, params=params), "Meta")
                pages += d.get("data", [])
                url, params = (d.get("paging") or {}).get("next"), None
    except publishers.PublishError as e:
        return _back(str(e))
    n_fb = n_ig = 0
    for p in pages:
        if not p.get("access_token"):
            continue
        db.upsert_account("facebook", p["id"], p["name"], p["access_token"])
        n_fb += 1
        brand = db.one("SELECT brand FROM accounts WHERE platform='facebook' AND external_id=?", (p["id"],))["brand"]
        ig = p.get("instagram_business_account")
        if ig:
            db.upsert_account(
                "instagram", ig["id"], "@" + ig.get("username", ig["id"]), p["access_token"],
                {"page_id": p["id"]}, brand=brand,
            )
            n_ig += 1
    if not n_fb:
        return _back("Meta: לא נמצאו עמודים. ודא שסימנת את העמודים במסך ההרשאות.")
    return _back(f"חוברו {n_fb} עמודי פייסבוק ו-{n_ig} חשבונות אינסטגרם", ok=True)


# ----------------------------------------------------------- Google OAuth


@app.get("/auth/google/start")
def google_start(request: Request):
    require_login(request)
    if not (db.get_setting("google_client_id") and db.get_setting("google_client_secret")):
        return _back("חסרים Client ID ו-Client Secret של Google בהגדרות")
    st = secrets.token_urlsafe(24)
    request.session["google_state"] = st
    qs = urlencode(
        {
            "client_id": db.get_setting("google_client_id"),
            "redirect_uri": public_url() + "/auth/google/callback",
            "response_type": "code",
            "scope": GOOGLE_SCOPES,
            "access_type": "offline",
            "prompt": "consent select_account",
            "state": st,
        }
    )
    return RedirectResponse(f"{GOOGLE_AUTH}?{qs}", 302)


@app.get("/auth/google/callback")
async def google_callback(request: Request, code: str = "", state: str = "", error: str = ""):
    require_login(request)
    if error or not code:
        return _back("Google: " + (error or "לא התקבל קוד"))
    if not state or state != request.session.pop("google_state", None):
        return _back("Google: בקשה לא תקפה, נסה שוב")
    async with httpx.AsyncClient(timeout=60) as c:
        r = await c.post(
            publishers.GOOGLE_TOKEN_URL,
            data={
                "client_id": db.get_setting("google_client_id"),
                "client_secret": db.get_setting("google_client_secret"),
                "code": code,
                "grant_type": "authorization_code",
                "redirect_uri": public_url() + "/auth/google/callback",
            },
        )
        tok = r.json() if r.status_code < 500 else {}
        if "refresh_token" not in tok:
            return _back("Google: לא התקבל refresh token (" + str(tok.get("error_description") or tok.get("error") or r.status_code) + ")")
        r = await c.get(
            f"{YT_API}/channels",
            params={"part": "snippet", "mine": "true"},
            headers={"Authorization": f"Bearer {tok['access_token']}"},
        )
        items = (r.json() or {}).get("items") or [] if r.status_code < 400 else []
    if not items:
        return _back("Google: לא נמצא ערוץ יוטיוב בחשבון שנבחר")
    ch = items[0]
    db.upsert_account("youtube", ch["id"], ch["snippet"]["title"], tok["refresh_token"])
    return _back(f"חובר ערוץ יוטיוב: {ch['snippet']['title']}", ok=True)


# ------------------------------------------------------------------ media


def _kind_of(name: str, content_type: str = "") -> str | None:
    ext = Path(name).suffix.lower()
    if ext in IMAGE_EXT or content_type.startswith("image/"):
        return "image"
    if ext in VIDEO_EXT or content_type.startswith("video/"):
        return "video"
    return None


def _to_jpeg(src: Path, dst: Path) -> None:
    # Instagram accepts JPEG only, so every image is normalised once at upload time.
    with Image.open(src) as im:
        im = ImageOps.exif_transpose(im)
        if im.mode in ("RGBA", "LA", "P"):
            im = im.convert("RGBA")
            bg = Image.new("RGB", im.size, (255, 255, 255))
            bg.paste(im, mask=im.split()[-1])
            im = bg
        else:
            im = im.convert("RGB")
        im.save(dst, "JPEG", quality=92)


def _assert_public_host(url: str) -> None:
    u = urlparse(url)
    if u.scheme not in ("http", "https") or not u.hostname:
        raise HTTPException(400, f"קישור לא תקין: {url}")
    if os.environ.get("ALLOW_PRIVATE_URLS"):
        return
    try:
        infos = socket.getaddrinfo(u.hostname, None)
    except OSError:
        raise HTTPException(400, f"לא ניתן לאתר את השרת של הקישור: {url}")
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved:
            raise HTTPException(400, "קישור לכתובת פנימית אינו מותר")


async def _download(url: str, folder: Path, index: int) -> dict:
    _assert_public_host(url)
    tmp = folder / f"dl{index}.part"
    async with httpx.AsyncClient(timeout=httpx.Timeout(600, connect=30), follow_redirects=True) as c:
        async with c.stream("GET", url) as r:
            if r.status_code >= 400:
                raise HTTPException(400, f"הורדת הקישור נכשלה (HTTP {r.status_code}): {url}")
            ctype = r.headers.get("content-type", "").split(";")[0].strip()
            kind = _kind_of(urlparse(str(r.url)).path, ctype)
            if not kind:
                raise HTTPException(400, f"הקישור אינו קובץ תמונה או וידאו ישיר ({ctype or 'סוג לא ידוע'}): {url}")
            total = 0
            with open(tmp, "wb") as f:
                async for chunk in r.aiter_bytes(1024 * 1024):
                    total += len(chunk)
                    if total > MAX_BYTES:
                        raise HTTPException(400, "הקובץ בקישור גדול מדי")
                    f.write(chunk)
            ext = Path(urlparse(str(r.url)).path).suffix.lower()
    return _finalise(tmp, folder, index, kind, ext)


def _finalise(tmp: Path, folder: Path, index: int, kind: str, ext: str) -> dict:
    if kind == "image":
        dst = folder / f"{index}.jpg"
        try:
            _to_jpeg(tmp, dst)
        except Exception:
            raise HTTPException(400, "אחת התמונות אינה קובץ תמונה תקין")
        finally:
            tmp.unlink(missing_ok=True)
    else:
        dst = folder / f"{index}{ext if ext in VIDEO_EXT else '.mp4'}"
        tmp.rename(dst)
    return {"file": dst.name, "kind": kind}


@app.get("/m/{token}/{name}")
def media(token: str, name: str):
    # Public on purpose: Meta fetches media from here. The token is unguessable and files are deleted after publishing.
    if not re.fullmatch(r"[a-f0-9]{32}", token) or not re.fullmatch(r"\d{1,3}\.[a-z0-9]{2,5}", name):
        raise HTTPException(404)
    path = db.MEDIA_DIR / token / name
    if not path.is_file():
        raise HTTPException(404)
    return FileResponse(path)


# ------------------------------------------------------------------ posts


def _parse_when(value: str) -> str:
    value = (value or "").strip()
    if not value or value == "now":
        return db.now_iso()
    try:
        local = datetime.fromisoformat(value).replace(tzinfo=TZ)
    except ValueError:
        raise HTTPException(400, "תאריך לא תקין")
    return local.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


async def _create_post(accs, caption, yt_title, when, files, url_list) -> int:
    """Shared by the web form and the automation API: store media, validate the mix, queue targets."""
    if not accs:
        raise HTTPException(400, "לא נבחר אף יעד")
    if not files and not url_list:
        raise HTTPException(400, "לא צורף קובץ או קישור")
    token = secrets.token_hex(16)
    folder = db.MEDIA_DIR / token
    folder.mkdir(parents=True)
    try:
        media_items, idx = [], 0
        for f in files:
            kind = _kind_of(f.filename, f.content_type or "")
            if not kind:
                raise HTTPException(400, f"סוג קובץ לא נתמך: {f.filename}")
            tmp, total = folder / f"up{idx}.part", 0
            with open(tmp, "wb") as out:
                while chunk := await f.read(1024 * 1024):
                    total += len(chunk)
                    if total > MAX_BYTES:
                        raise HTTPException(400, f"הקובץ גדול מדי: {f.filename}")
                    out.write(chunk)
            media_items.append(_finalise(tmp, folder, idx, kind, Path(f.filename).suffix.lower()))
            idx += 1
        for u in url_list:
            media_items.append(await _download(u, folder, idx))
            idx += 1

        kinds = {m["kind"] for m in media_items}
        if kinds == {"video"} and len(media_items) == 1:
            kind = "video"
        elif kinds == {"image"}:
            kind = "images"
        else:
            raise HTTPException(400, "פוסט יכול להכיל סרטון אחד, או תמונה אחת או יותר (קרוסלה). לא שילוב.")
        platforms = {a["platform"] for a in accs}
        if kind == "images" and "youtube" in platforms:
            raise HTTPException(400, "יוטיוב מקבל רק וידאו. הסר את יעדי היוטיוב או העלה סרטון.")
        if kind == "images" and len(media_items) > 10 and "instagram" in platforms:
            raise HTTPException(400, "קרוסלה באינסטגרם מוגבלת ל-10 תמונות")
        if kind == "video" and "youtube" in platforms and not (yt_title.strip() or caption.strip()):
            raise HTTPException(400, "חסרה כותרת ליוטיוב")
    except BaseException:
        shutil.rmtree(folder, ignore_errors=True)
        raise

    post_id = db.ex(
        "INSERT INTO posts(kind,caption,yt_title,media,media_token,scheduled_at,created_at) VALUES(?,?,?,?,?,?,?)",
        (kind, caption, yt_title.strip(), json.dumps(media_items), token, when, db.now_iso()),
    )
    for a in accs:
        db.ex("INSERT INTO targets(post_id,account_id) VALUES(?,?)", (post_id, a["id"]))
    return post_id


@app.post("/api/posts")
async def create_post(
    request: Request,
    caption: str = Form(""),
    yt_title: str = Form(""),
    scheduled_at: str = Form(""),
    account_ids: str = Form(""),
    urls: str = Form(""),
    files: list[UploadFile] = File(default=[]),
):
    require_login(request)
    ids = [int(x) for x in account_ids.split(",") if x.strip().isdigit()]
    accs = db.q(f"SELECT * FROM accounts WHERE id IN ({','.join('?' * len(ids))})", ids) if ids else []
    post_id = await _create_post(
        accs, caption, yt_title, _parse_when(scheduled_at),
        [f for f in files if f.filename], [u.strip() for u in urls.splitlines() if u.strip()],
    )
    return {"ok": True, "id": post_id}


# ------------------------------------------------- automation API (token)
# For scheduled tasks and scripts: same queue as the web form, authenticated by a bearer token.


def require_token(request: Request) -> None:
    stored = db.get_setting("api_token_hash")
    auth = request.headers.get("authorization", "")
    given = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
    if not stored or not given or not hmac.compare_digest(hashlib.sha256(given.encode()).hexdigest(), stored):
        raise HTTPException(401, "invalid or missing API token")


@app.post("/api/token")
def new_token(request: Request):
    require_login(request)
    token = "sp_" + secrets.token_urlsafe(32)
    db.set_setting("api_token_hash", hashlib.sha256(token.encode()).hexdigest())
    return {"token": token}  # shown once; only its hash is kept


def _post_status(post_id: int) -> dict:
    post = db.one("SELECT id, kind, scheduled_at FROM posts WHERE id=?", (post_id,))
    if not post:
        raise HTTPException(404, "post not found")
    post["targets"] = db.q(
        """SELECT a.brand, a.platform, a.name, t.status, t.attempts, t.error, t.result_url, t.published_at
           FROM targets t JOIN accounts a ON a.id=t.account_id WHERE t.post_id=?""",
        (post_id,),
    )
    return post


@app.get("/api/v1/accounts")
def v1_accounts(request: Request):
    require_token(request)
    return db.q("SELECT id, platform, name, brand FROM accounts ORDER BY brand, platform")


@app.post("/api/v1/posts")
async def v1_create(request: Request):
    require_token(request)
    body = await request.json()
    accs, missing = [], []
    for t in body.get("targets") or []:
        if isinstance(t, int):
            row = db.one("SELECT * FROM accounts WHERE id=?", (t,))
        else:
            row = db.one(
                "SELECT * FROM accounts WHERE lower(brand)=lower(?) AND platform=?",
                (str(t.get("brand", "")), str(t.get("platform", "")).lower()),
            )
        (accs.append(row) if row else missing.append(t))
    if missing:
        # Refuse the whole post rather than silently publishing to fewer places than asked.
        raise HTTPException(400, f"unknown targets: {json.dumps(missing, ensure_ascii=False)}")
    urls = body.get("media_urls") or []
    if not isinstance(urls, list) or not all(isinstance(u, str) for u in urls):
        raise HTTPException(400, "media_urls must be a list of URLs")
    post_id = await _create_post(
        accs, str(body.get("caption", "")), str(body.get("yt_title", "")),
        _parse_when(str(body.get("scheduled_at", ""))), [], urls,
    )
    return _post_status(post_id)


@app.get("/api/v1/posts/{post_id}")
def v1_status(post_id: int, request: Request):
    require_token(request)
    return _post_status(post_id)


@app.get("/api/posts")
def list_posts(request: Request, start: str = "", end: str = ""):
    require_login(request)
    where, params = "", []
    if start and end:
        where, params = "WHERE scheduled_at>=? AND scheduled_at<?", [start, end]
    posts = db.q(f"SELECT * FROM posts {where} ORDER BY scheduled_at LIMIT 500", params)
    if not posts:
        return []
    ids = [p["id"] for p in posts]
    targets = db.q(
        f"""SELECT t.id, t.post_id, t.status, t.attempts, t.error, t.result_url, t.published_at,
                   a.platform, a.name, a.brand
            FROM targets t JOIN accounts a ON a.id=t.account_id
            WHERE t.post_id IN ({','.join('?' * len(ids))})""",
        ids,
    )
    by_post: dict[int, list] = {}
    for t in targets:
        by_post.setdefault(t["post_id"], []).append(t)
    out = []
    for p in posts:
        media_list = json.loads(p["media"])
        thumb = None
        if not p["media_deleted"] and p["kind"] == "images" and media_list:
            thumb = f"/m/{p['media_token']}/{media_list[0]['file']}"
        out.append(
            {
                "id": p["id"], "kind": p["kind"], "caption": p["caption"], "yt_title": p["yt_title"],
                "scheduled_at": p["scheduled_at"], "count": len(media_list), "thumb": thumb,
                "targets": by_post.get(p["id"], []),
            }
        )
    return out


@app.patch("/api/posts/{post_id}")
async def edit_post(post_id: int, request: Request):
    require_login(request)
    body = await request.json()
    busy = db.one("SELECT COUNT(*) n FROM targets WHERE post_id=? AND status!='pending'", (post_id,))["n"]
    if busy:
        raise HTTPException(400, "אפשר לערוך רק פוסט שעוד לא התחיל להתפרסם")
    if "scheduled_at" in body:
        db.ex("UPDATE posts SET scheduled_at=? WHERE id=?", (_parse_when(body["scheduled_at"]), post_id))
    if "caption" in body:
        db.ex("UPDATE posts SET caption=? WHERE id=?", (body["caption"], post_id))
    if "yt_title" in body:
        db.ex("UPDATE posts SET yt_title=? WHERE id=?", (body["yt_title"], post_id))
    return {"ok": True}


@app.delete("/api/posts/{post_id}")
def delete_post(post_id: int, request: Request):
    require_login(request)
    post = db.one("SELECT * FROM posts WHERE id=?", (post_id,))
    if not post:
        raise HTTPException(404)
    if db.one("SELECT COUNT(*) n FROM targets WHERE post_id=? AND status='processing'", (post_id,))["n"]:
        raise HTTPException(400, "הפוסט מתפרסם כרגע, נסה שוב בעוד דקה")
    shutil.rmtree(db.MEDIA_DIR / post["media_token"], ignore_errors=True)
    db.ex("DELETE FROM posts WHERE id=?", (post_id,))
    return {"ok": True}


@app.post("/api/targets/{target_id}/retry")
def retry_target(target_id: int, request: Request):
    require_login(request)
    t = db.one(
        "SELECT t.status, p.media_deleted FROM targets t JOIN posts p ON p.id=t.post_id WHERE t.id=?",
        (target_id,),
    )
    if not t or t["status"] != "failed":
        raise HTTPException(400, "אפשר לנסות שוב רק יעד שנכשל")
    if t["media_deleted"]:
        raise HTTPException(400, "קובצי המדיה כבר נמחקו. צור את הפוסט מחדש.")
    db.ex("UPDATE targets SET status='pending', attempts=0, next_try_at=NULL, error=NULL WHERE id=?", (target_id,))
    return {"ok": True}


# ------------------------------------------------------------------ pages


@app.get("/health")
def health():
    return {"ok": True}


LEGAL = """<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{title}</title><body style="font-family:system-ui;max-width:680px;margin:48px auto;padding:0 20px;line-height:1.6">
<h1>{title}</h1>{body}</body></html>"""


@app.get("/privacy", response_class=HTMLResponse)
def privacy():
    return LEGAL.format(
        title="Privacy Policy",
        body="<p>This is a private, single-user publishing tool. It is used only by its owner to schedule and publish "
        "content to the owner's own Facebook Pages, Instagram accounts and YouTube channels.</p>"
        "<p>The tool stores access tokens for the owner's accounts and the media and captions the owner uploads, "
        "solely to publish them. Media files are deleted after publishing. No data is collected from other people, "
        "and nothing is shared with or sold to third parties.</p>"
        "<p>To delete all stored data, the owner removes the connected accounts in the tool or deletes the deployment.</p>",
    )


@app.get("/terms", response_class=HTMLResponse)
def terms():
    return LEGAL.format(
        title="Terms of Service",
        body="<p>This tool is operated by its owner for the owner's personal use only and is not offered to the public. "
        "It is provided as is, without warranty. Use of the connected platforms remains subject to their own terms.</p>",
    )


@app.get("/", response_class=HTMLResponse)
def index():
    return FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-cache"})


@app.exception_handler(HTTPException)
async def http_error(_request, exc: HTTPException):
    return JSONResponse({"error": exc.detail}, status_code=exc.status_code)
