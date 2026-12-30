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
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlencode, urlparse
from zoneinfo import ZoneInfo

import httpx
from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from PIL import Image, ImageOps
from starlette.middleware.sessions import SessionMiddleware

from . import db, insights, publishers, scheduler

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
# Asked for only by the "reconnect with insights" button, so an app that does not have these
# permissions yet can still connect for publishing.
META_INSIGHTS_SCOPES = "instagram_manage_insights,read_insights"
GOOGLE_USERINFO = os.environ.get("GOOGLE_USERINFO_URL", "https://openidconnect.googleapis.com/v1/userinfo")
GOOGLE_SCOPES = "https://www.googleapis.com/auth/youtube.upload https://www.googleapis.com/auth/youtube.readonly"
IMAGE_EXT = {".jpg", ".jpeg", ".png", ".webp", ".heic", ".bmp", ".gif"}
VIDEO_EXT = {".mp4", ".mov", ".m4v", ".webm"}
COVER_INDEX = 999  # the cover is stored beside the media as 999.jpg, outside the media list
COVER_MAX_BYTES = 8 * 1024 * 1024  # Instagram's limit for a reel cover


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
        "google_login": bool(owner_email() and db.get_setting("google_client_id") and db.get_setting("google_client_secret")),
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


# Sign-in with the owner's Google account. It reuses the Google app and redirect URI that connect
# YouTube, so nothing has to change in Google Cloud; the session's state value tells the two flows apart.


def owner_email() -> str:
    return os.environ.get("OWNER_EMAIL", "").strip().lower()


@app.get("/auth/login")
def login_start(request: Request):
    if request.session.get("ok"):
        return RedirectResponse("/studio", 302)
    if not (owner_email() and db.get_setting("google_client_id") and db.get_setting("google_client_secret")):
        return RedirectResponse("/studio", 302)  # Google sign-in not configured yet: the password screen
    st = secrets.token_urlsafe(24)
    request.session["login_state"] = st
    qs = urlencode(
        {
            "client_id": db.get_setting("google_client_id"),
            "redirect_uri": public_url() + "/auth/google/callback",
            "response_type": "code",
            "scope": "openid email",
            "prompt": "select_account",
            "state": st,
        }
    )
    return RedirectResponse(f"{GOOGLE_AUTH}?{qs}", 302)


async def _finish_login(request: Request, code: str, error: str) -> RedirectResponse:
    denied = RedirectResponse("/?signin=denied", 302)
    failed = RedirectResponse("/?signin=failed", 302)
    if error or not code:
        return failed
    async with httpx.AsyncClient(timeout=30) as c:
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
        access = (r.json() if r.status_code < 500 else {}).get("access_token")
        if not access:
            return failed
        r = await c.get(GOOGLE_USERINFO, headers={"Authorization": f"Bearer {access}"})
        who = r.json() if r.status_code == 200 else {}
    email = str(who.get("email", "")).strip().lower()
    if not email or who.get("email_verified") not in (True, "true"):
        return failed
    if not owner_email() or not hmac.compare_digest(email.encode(), owner_email().encode()):
        log.warning("sign-in refused for a Google account that is not the owner")
        return denied
    request.session.clear()
    request.session["ok"] = True
    return RedirectResponse("/studio", 302)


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
    return RedirectResponse("/studio?" + urlencode({"tab": "accounts", "ok" if ok else "err": msg}), 302)


@app.get("/auth/meta/start")
def meta_start(request: Request, insights: int = 0):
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
            "scope": META_SCOPES + ("," + META_INSIGHTS_SCOPES if insights else ""),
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
    login_state = request.session.pop("login_state", None)
    if login_state and state and hmac.compare_digest(state.encode(), login_state.encode()):
        return await _finish_login(request, code, error)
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


def _str_list(value, name: str) -> list[str]:
    """A list of strings. Some clients send arrays as JSON text; anything else is refused, never split into characters."""
    if value in (None, "", []):
        return []
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            raise HTTPException(400, f"{name} must be a list of strings")
    if not isinstance(value, list) or not all(isinstance(x, str) for x in value):
        raise HTTPException(400, f"{name} must be a list of strings")
    return value


def _clean_options(options, kind: str, n_media: int) -> dict:
    """Keep only options that apply to this post, and reject ones that would be silently ignored."""
    o, out = options or {}, {}
    trial = o.get("ig_trial")
    if trial:
        if trial not in ("SS_PERFORMANCE", "MANUAL"):
            raise HTTPException(400, "Trial Reel: ערך לא תקין (SS_PERFORMANCE או MANUAL)")
        if kind != "video":
            raise HTTPException(400, "Trial Reel אפשרי רק לסרטון")
        out["ig_trial"] = trial
    alts = _str_list(o.get("alt_texts"), "image_alt_texts")
    if alts:
        if kind != "images" or len(alts) != n_media:
            raise HTTPException(400, f"טקסט חלופי: צריך טקסט אחד לכל תמונה ({n_media}), התקבלו {len(alts)}")
        out["alt_texts"] = alts
    tags = _str_list(o.get("yt_tags"), "youtube_tags")
    if tags:
        out["yt_tags"] = tags
    if o.get("yt_category"):
        out["yt_category"] = str(o["yt_category"])
    return out


async def _store_cover(folder: Path, cover_file, cover_url: str) -> str:
    """Save the cover image of a video as a JPEG in the post's media folder and return its file name."""
    if cover_file is not None:
        if _kind_of(cover_file.filename, cover_file.content_type or "") != "image":
            raise HTTPException(400, "הקאבר חייב להיות קובץ תמונה")
        tmp, total = folder / "cover.part", 0
        with open(tmp, "wb") as out:
            while chunk := await cover_file.read(1024 * 1024):
                total += len(chunk)
                if total > 50 * 1024 * 1024:
                    raise HTTPException(400, "תמונת הקאבר גדולה מדי")
                out.write(chunk)
        item = _finalise(tmp, folder, COVER_INDEX, "image", "")
    else:
        item = await _download(cover_url, folder, COVER_INDEX)
        if item["kind"] != "image":
            (folder / item["file"]).unlink(missing_ok=True)
            raise HTTPException(400, f"cover_url must point to an image file: {cover_url}")
    if (folder / item["file"]).stat().st_size > COVER_MAX_BYTES:
        raise HTTPException(400, "תמונת הקאבר גדולה מ-8MB אחרי המרה ל-JPEG. הקטן אותה.")
    return item["file"]


async def _set_cover(post_id: int, cover_url: str) -> None:
    """Add or replace the cover of a video post that has not started publishing."""
    post = db.one("SELECT * FROM posts WHERE id=?", (post_id,))
    if not post:
        raise HTTPException(404, "post not found")
    if post["kind"] != "video":
        raise HTTPException(400, "קאבר אפשרי רק לסרטון (cover is for video posts only)")
    if post["media_deleted"] or db.one("SELECT COUNT(*) n FROM targets WHERE post_id=? AND status!='pending'", (post_id,))["n"]:
        raise HTTPException(400, "this post already started or finished publishing; its cover can no longer be set from here")
    if not (cover_url or "").strip():
        raise HTTPException(400, "cover_url is required")
    folder = db.MEDIA_DIR / post["media_token"]
    try:
        name = await _store_cover(folder, None, cover_url.strip())
    finally:
        (folder / f"dl{COVER_INDEX}.part").unlink(missing_ok=True)
    opts = json.loads(post["options"] or "{}")
    opts["cover"] = name
    db.ex("UPDATE posts SET options=? WHERE id=?", (json.dumps(opts, ensure_ascii=False), post_id))


async def _create_post(accs, caption, yt_title, when, files, url_list, options=None, cover_file=None, cover_url="") -> int:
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
        opts = _clean_options(options, kind, len(media_items))
        cover_url = (cover_url or "").strip()
        if cover_file is not None or cover_url:
            if kind != "video":
                raise HTTPException(400, "קאבר אפשרי רק לסרטון (cover is for video posts only)")
            opts["cover"] = await _store_cover(folder, cover_file, cover_url)
    except BaseException:
        shutil.rmtree(folder, ignore_errors=True)
        raise

    post_id = db.ex(
        "INSERT INTO posts(kind,caption,yt_title,media,media_token,scheduled_at,created_at,options) VALUES(?,?,?,?,?,?,?,?)",
        (kind, caption, yt_title.strip(), json.dumps(media_items), token, when, db.now_iso(),
         json.dumps(opts, ensure_ascii=False)),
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
    ig_trial: str = Form(""),
    files: list[UploadFile] = File(default=[]),
    cover: UploadFile | None = File(default=None),
):
    require_login(request)
    ids = [int(x) for x in account_ids.split(",") if x.strip().isdigit()]
    accs = db.q(f"SELECT * FROM accounts WHERE id IN ({','.join('?' * len(ids))})", ids) if ids else []
    post_id = await _create_post(
        accs, caption, yt_title, _parse_when(scheduled_at),
        [f for f in files if f.filename], [u.strip() for u in urls.splitlines() if u.strip()],
        {"ig_trial": "SS_PERFORMANCE"} if ig_trial else None,
        cover_file=cover if cover is not None and cover.filename else None,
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
    post = db.one("SELECT id, kind, scheduled_at, options FROM posts WHERE id=?", (post_id,))
    if not post:
        raise HTTPException(404, "post not found")
    post["options"] = json.loads(post["options"] or "{}")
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
        cover_url=str(body.get("cover_url") or ""),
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
        options = json.loads(p.get("options") or "{}")
        if not p["media_deleted"] and p["kind"] == "images" and media_list:
            thumb = f"/m/{p['media_token']}/{media_list[0]['file']}"
        elif not p["media_deleted"] and options.get("cover"):
            thumb = f"/m/{p['media_token']}/{options['cover']}"
        out.append(
            {
                "id": p["id"], "kind": p["kind"], "caption": p["caption"], "yt_title": p["yt_title"],
                "scheduled_at": p["scheduled_at"], "count": len(media_list), "thumb": thumb,
                "options": options,
                "targets": by_post.get(p["id"], []),
            }
        )
    return out


@app.get("/api/insights")
async def get_insights(request: Request, brand: str = "", days: int = 30, refresh: int = 0):
    require_login(request)
    return await insights.report(brand, days, bool(refresh))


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


# ------------------------------------------------------- MCP connector
# A minimal Streamable-HTTP MCP server so Claude can queue posts the way it used to through a
# third-party connector. Stateless JSON responses; the secret in the path is the only credential.

MCP_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
MCP_INSTRUCTIONS = (
    "Publishing queue for the owner's own channels (Facebook Pages, Instagram, YouTube). "
    "Call list_channels first: channel names and platforms must match exactly. "
    "schedule_post takes public media URLs (one video, or 1-10 images for a carousel); the server "
    "downloads them immediately, so a link only has to be valid at call time. Times are "
    "Asia/Jerusalem local time, 'YYYY-MM-DDTHH:MM', or 'now'. Publishing is public and cannot be "
    "undone from here: schedule only what the owner approved, then confirm with get_post_status."
)
MCP_TOOLS = [
    {
        "name": "list_channels",
        "title": "List channels",
        "description": "List the connected channels (brands) and which platforms each one has.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
        "annotations": {"readOnlyHint": True},
    },
    {
        "name": "schedule_post",
        "title": "Schedule or publish a post",
        "description": (
            "Queue a post for one channel on one or more platforms. Media: exactly one video URL, or "
            "1-10 image URLs (carousel). YouTube accepts video only. publish_at is Asia/Jerusalem "
            "local time 'YYYY-MM-DDTHH:MM', or 'now' to publish within a minute. For a video, cover_url "
            "sets the cover image people see on the profile grid."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "channel": {"type": "string", "description": "Channel name exactly as list_channels returns it"},
                "platforms": {"type": "array", "items": {"type": "string", "enum": ["facebook", "instagram", "youtube"]}, "minItems": 1},
                "media_urls": {"type": "array", "items": {"type": "string"}, "minItems": 1, "maxItems": 10},
                "caption": {"type": "string"},
                "youtube_title": {"type": "string", "description": "Required when YouTube is a target; max 100 characters"},
                "publish_at": {"type": "string", "description": "'YYYY-MM-DDTHH:MM' in Asia/Jerusalem, or 'now'"},
                "instagram_trial_reel": {"type": "string", "enum": ["SS_PERFORMANCE", "MANUAL"], "description": "Video only: publish the Instagram reel as a Trial Reel (non-followers first). If Instagram refuses, the post fails rather than going out as a regular reel."},
                "image_alt_texts": {"type": "array", "items": {"type": "string"}, "description": "Images only: one alt text per image, same order as media_urls (used on Instagram)."},
                "cover_url": {"type": "string", "description": "Video only: public URL of a cover image (JPEG or PNG, 9:16, e.g. 1080x1920; keep the text inside the centre 3:4 area, which is what the Instagram grid shows). Instagram uses it as the reel cover. On Facebook and YouTube it is set as the thumbnail after the video is live, best effort: if that fails the video stays published and the status carries a note. A cover cannot be added or changed after the post is published."},
                "youtube_tags": {"type": "array", "items": {"type": "string"}},
                "youtube_category_id": {"type": "string", "description": "YouTube category id, e.g. '24' Entertainment, '10' Music. Default '22'."},
            },
            "required": ["channel", "platforms", "media_urls", "caption", "publish_at"],
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": True},
    },
    {
        "name": "set_post_cover",
        "title": "Set the cover of a pending video",
        "description": (
            "Add or replace the cover image of a video post that has not started publishing. Same image "
            "rules and per-platform behaviour as cover_url in schedule_post. Refused once the post is live."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {"post_id": {"type": "integer"}, "cover_url": {"type": "string", "description": "Public URL of a JPEG or PNG, 9:16"}},
            "required": ["post_id", "cover_url"],
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": True},
    },
    {
        "name": "get_post_status",
        "title": "Get post status",
        "description": "Status of one queued post per platform: pending, processing, published (with link) or failed (with reason).",
        "inputSchema": {"type": "object", "properties": {"post_id": {"type": "integer"}}, "required": ["post_id"], "additionalProperties": False},
        "annotations": {"readOnlyHint": True},
    },
    {
        "name": "list_posts",
        "title": "List posts",
        "description": "Posts scheduled between two Asia/Jerusalem dates (inclusive), with per-platform status.",
        "inputSchema": {
            "type": "object",
            "properties": {"from_date": {"type": "string", "description": "YYYY-MM-DD"}, "to_date": {"type": "string", "description": "YYYY-MM-DD"}},
            "required": ["from_date", "to_date"],
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": True},
    },
    {
        "name": "reschedule_failed_post",
        "title": "Reschedule a failed post",
        "description": (
            "Give a post whose publishing failed a new time. Every failed platform goes back to pending and "
            "is published at publish_at; platforms that already published are left alone, so nothing is "
            "posted twice. Refused if nothing failed, if a platform is still publishing, or if the media "
            "was already deleted (failed posts keep their media for a week). If the failure says the server "
            "restarted mid-publish, check the page first: the post may be live."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "post_id": {"type": "integer"},
                "publish_at": {"type": "string", "description": "'YYYY-MM-DDTHH:MM' in Asia/Jerusalem, or 'now'"},
            },
            "required": ["post_id", "publish_at"],
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": True},
    },
    {
        "name": "get_insights",
        "title": "Get post performance",
        "description": (
            "How a channel's published posts perform on Instagram, Facebook and YouTube: views, reach, likes, "
            "comments, shares, saves, average watch time in seconds and skip rate in percent (left within 3 "
            "seconds). Lifetime totals per post, for posts published in the last `days`, including posts that "
            "were not published through this queue. null means the platform did not give that number, not zero. "
            "Check `accounts[].error` before drawing conclusions. Data is cached for up to 3 hours unless "
            "refresh is true."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "channel": {"type": "string", "description": "Channel name exactly as list_channels returns it"},
                "days": {"type": "integer", "minimum": 1, "maximum": 90, "description": "Default 30"},
                "refresh": {"type": "boolean", "description": "Read fresh numbers from the platforms now"},
            },
            "required": ["channel"],
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": True, "openWorldHint": True},
    },
    {
        "name": "cancel_post",
        "title": "Cancel a pending post",
        "description": "Remove a post that has not started publishing. Cannot unpublish something already live.",
        "inputSchema": {"type": "object", "properties": {"post_id": {"type": "integer"}}, "required": ["post_id"], "additionalProperties": False},
        "annotations": {"readOnlyHint": False, "destructiveHint": True},
    },
]


def _local(iso_utc: str) -> str:
    return datetime.fromisoformat(iso_utc.replace("Z", "+00:00")).astimezone(TZ).strftime("%Y-%m-%dT%H:%M")


def _post_view(post_id: int) -> dict:
    p = _post_status(post_id)
    p["publish_at_local"] = _local(p.pop("scheduled_at"))
    return p


async def _mcp_tool(name: str, args: dict):
    if name == "list_channels":
        brands: dict[str, list] = {}
        for a in db.q("SELECT brand, platform, name FROM accounts ORDER BY brand, platform"):
            brands.setdefault(a["brand"], []).append({"platform": a["platform"], "account": a["name"]})
        return [{"channel": b, "platforms": v} for b, v in brands.items()]
    if name == "schedule_post":
        channel, wanted = str(args.get("channel", "")), [x.lower() for x in _str_list(args.get("platforms"), "platforms")]
        rows = db.q("SELECT * FROM accounts WHERE lower(brand)=lower(?)", (channel,))
        if not rows:
            raise HTTPException(400, f"unknown channel '{channel}'. Call list_channels for the exact names.")
        have = {r["platform"]: r for r in rows}
        missing = [w for w in wanted if w not in have]
        if missing or not wanted:
            raise HTTPException(400, f"channel '{channel}' has {sorted(have)}; requested {wanted or 'nothing'}")
        when_raw = str(args.get("publish_at", "")).strip()
        if not when_raw:
            raise HTTPException(400, "publish_at is required ('YYYY-MM-DDTHH:MM' Asia/Jerusalem, or 'now')")
        when = _parse_when(when_raw)
        if when_raw != "now" and when < db.now_iso():
            # A past time would publish immediately; make that an explicit choice instead of a typo's side effect.
            raise HTTPException(400, f"publish_at {when_raw} is in the past (Asia/Jerusalem). Use 'now' to publish immediately.")
        urls = _str_list(args.get("media_urls"), "media_urls")
        if args.get("instagram_trial_reel") and "instagram" not in wanted:
            raise HTTPException(400, "instagram_trial_reel was set but instagram is not among the platforms")
        post_id = await _create_post(
            [have[w] for w in wanted], str(args.get("caption", "")), str(args.get("youtube_title", "")), when, [], urls,
            {"ig_trial": args.get("instagram_trial_reel"), "alt_texts": args.get("image_alt_texts"),
             "yt_tags": args.get("youtube_tags"), "yt_category": args.get("youtube_category_id")},
            cover_url=str(args.get("cover_url") or ""),
        )
        return _post_view(post_id)
    if name == "set_post_cover":
        post_id = int(args.get("post_id", 0))
        await _set_cover(post_id, str(args.get("cover_url") or ""))
        return _post_view(post_id)
    if name == "get_post_status":
        return _post_view(int(args.get("post_id", 0)))
    if name == "list_posts":
        try:
            start = datetime.fromisoformat(str(args["from_date"])).replace(tzinfo=TZ)
            end = datetime.fromisoformat(str(args["to_date"])).replace(tzinfo=TZ) + timedelta(days=1)
        except (KeyError, ValueError):
            raise HTTPException(400, "from_date and to_date must be YYYY-MM-DD")
        fmt = lambda d: d.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        ids = db.q("SELECT id, caption FROM posts WHERE scheduled_at>=? AND scheduled_at<? ORDER BY scheduled_at LIMIT 200", (fmt(start), fmt(end)))
        return [dict(_post_view(r["id"]), caption=r["caption"][:200]) for r in ids]
    if name == "reschedule_failed_post":
        post_id = int(args.get("post_id", 0))
        post = db.one("SELECT id, media_deleted FROM posts WHERE id=?", (post_id,))
        if not post:
            raise HTTPException(404, "post not found")
        counts = {r["status"]: r["n"] for r in db.q("SELECT status, COUNT(*) n FROM targets WHERE post_id=? GROUP BY status", (post_id,))}
        if not counts.get("failed"):
            raise HTTPException(400, "this post has no failed platform to reschedule")
        if counts.get("processing"):
            raise HTTPException(400, "a platform of this post is publishing right now; try again in a minute")
        if post["media_deleted"]:
            raise HTTPException(400, "the media of this post was already deleted; create the post again with schedule_post")
        when_raw = str(args.get("publish_at", "")).strip()
        if not when_raw:
            raise HTTPException(400, "publish_at is required ('YYYY-MM-DDTHH:MM' Asia/Jerusalem, or 'now')")
        when = _parse_when(when_raw)
        if when_raw != "now" and when < db.now_iso():
            raise HTTPException(400, f"publish_at {when_raw} is in the past (Asia/Jerusalem). Use 'now' to publish immediately.")
        db.ex("UPDATE posts SET scheduled_at=? WHERE id=?", (when, post_id))
        db.ex("UPDATE targets SET status='pending', attempts=0, next_try_at=NULL, error=NULL WHERE post_id=? AND status='failed'", (post_id,))
        return _post_view(post_id)
    if name == "get_insights":
        channel = str(args.get("channel", ""))
        if not db.one("SELECT id FROM accounts WHERE lower(brand)=lower(?)", (channel,)):
            raise HTTPException(400, f"unknown channel '{channel}'. Call list_channels for the exact names.")
        return await insights.report(channel, int(args.get("days") or 30), bool(args.get("refresh")))
    if name == "cancel_post":
        post_id = int(args.get("post_id", 0))
        post = db.one("SELECT * FROM posts WHERE id=?", (post_id,))
        if not post:
            raise HTTPException(404, "post not found")
        if db.one("SELECT COUNT(*) n FROM targets WHERE post_id=? AND status!='pending'", (post_id,))["n"]:
            raise HTTPException(400, "this post already started or finished publishing and cannot be cancelled")
        shutil.rmtree(db.MEDIA_DIR / post["media_token"], ignore_errors=True)
        db.ex("DELETE FROM posts WHERE id=?", (post_id,))
        return {"cancelled": post_id}
    raise HTTPException(404, f"unknown tool: {name}")


async def _mcp_dispatch(msg: dict):
    method, mid, params = msg.get("method"), msg.get("id"), msg.get("params") or {}
    if mid is None:
        return None  # notification: nothing to answer
    ok = lambda result: {"jsonrpc": "2.0", "id": mid, "result": result}
    if method == "initialize":
        asked = params.get("protocolVersion")
        return ok({
            "protocolVersion": asked if asked in MCP_VERSIONS else MCP_VERSIONS[0],
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": "social-publisher", "title": "Social Publisher", "version": "1.0.0"},
            "instructions": MCP_INSTRUCTIONS,
        })
    if method == "ping":
        return ok({})
    if method == "tools/list":
        return ok({"tools": MCP_TOOLS})
    if method == "tools/call":
        try:
            data = await _mcp_tool(str(params.get("name")), params.get("arguments") or {})
            return ok({"content": [{"type": "text", "text": json.dumps(data, ensure_ascii=False)}], "isError": False})
        except HTTPException as e:
            # Tool-level failure: reported to the model as an error result it can read and act on.
            return ok({"content": [{"type": "text", "text": str(e.detail)}], "isError": True})
        except Exception as e:  # noqa: BLE001
            log.exception("mcp tool failed")
            return ok({"content": [{"type": "text", "text": f"internal error: {type(e).__name__}"}], "isError": True})
    return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"method not found: {method}"}}


def _mcp_auth(secret: str) -> None:
    stored = db.get_setting("mcp_secret_hash")
    if not stored or not hmac.compare_digest(hashlib.sha256(secret.encode()).hexdigest(), stored):
        raise HTTPException(404, "not found")


@app.post("/mcp/{secret}")
async def mcp_endpoint(secret: str, request: Request):
    _mcp_auth(secret)
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}}, status_code=400)
    if isinstance(body, list):
        out = [r for r in [await _mcp_dispatch(m) for m in body if isinstance(m, dict)] if r is not None]
        return JSONResponse(out) if out else Response(status_code=202)
    if not isinstance(body, dict):
        return JSONResponse({"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "invalid request"}}, status_code=400)
    result = await _mcp_dispatch(body)
    return JSONResponse(result) if result is not None else Response(status_code=202)


@app.get("/mcp/{secret}")
@app.delete("/mcp/{secret}")
def mcp_no_stream(secret: str):
    _mcp_auth(secret)
    # No server-initiated stream and no sessions: the spec's answer for both is 405.
    return Response(status_code=405, headers={"Allow": "POST"})


@app.post("/api/mcp-secret")
def new_mcp_secret(request: Request):
    require_login(request)
    secret = secrets.token_urlsafe(32)
    db.set_setting("mcp_secret_hash", hashlib.sha256(secret.encode()).hexdigest())
    return {"url": f"{public_url()}/mcp/{secret}"}  # shown once; only the hash is kept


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
def home():
    return FileResponse(STATIC / "landing.html", headers={"Cache-Control": "no-cache"})


@app.get("/studio", response_class=HTMLResponse)
def studio():
    # The page itself holds no data; every API call behind it requires the signed-in session.
    return FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-cache"})


app.mount("/assets", StaticFiles(directory=STATIC / "assets"), name="assets")


@app.exception_handler(HTTPException)
async def http_error(_request, exc: HTTPException):
    return JSONResponse({"error": exc.detail}, status_code=exc.status_code)
