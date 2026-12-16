"""Publishing to Facebook Pages, Instagram and YouTube through their official APIs."""
import asyncio
import json
import os
from pathlib import Path

import httpx

from . import db

GRAPH_VERSION = os.environ.get("GRAPH_VERSION", "v25.0")
GRAPH = os.environ.get("GRAPH_BASE", "https://graph.facebook.com") + "/" + GRAPH_VERSION
GOOGLE_TOKEN_URL = os.environ.get("GOOGLE_TOKEN_URL", "https://oauth2.googleapis.com/token")
YT_UPLOAD_URL = os.environ.get(
    "YT_UPLOAD_URL", "https://www.googleapis.com/upload/youtube/v3/videos"
)
YT_API = os.environ.get("YT_API_BASE", "https://www.googleapis.com/youtube/v3")
YT_THUMB_URL = os.environ.get(
    "YT_THUMB_URL", "https://www.googleapis.com/upload/youtube/v3/thumbnails/set"
)
POLL_SECONDS = float(os.environ.get("POLL_SECONDS", "5"))
TIMEOUT = httpx.Timeout(120.0, connect=30.0)


class PublishError(Exception):
    pass


def _check(r: httpx.Response, what: str) -> dict:
    try:
        data = r.json()
    except Exception:
        data = {}
    if r.status_code >= 400 or (isinstance(data, dict) and "error" in data):
        err = data.get("error") if isinstance(data, dict) else None
        if isinstance(err, dict):
            msg = err.get("error_user_msg") or err.get("message") or json.dumps(err)
            code = err.get("code")
            raise PublishError(f"{what}: {msg}" + (f" (code {code})" if code else ""))
        raise PublishError(f"{what}: HTTP {r.status_code} {r.text[:300]}")
    return data


def _why(e: Exception) -> str:
    return str(e) if isinstance(e, PublishError) else f"{type(e).__name__}: {e}"


# Every publisher returns (link, note). The note is shown next to a post that did go live but not
# exactly as asked. `live(link)` is called the moment the post is public, before any best-effort
# extra such as a cover image, so a crash during the extra can never lead to a second upload.

# ---------------------------------------------------------------- Facebook

async def publish_facebook(
    account: dict, post: dict, media_urls: list[str], cover: Path | None = None, live=None
) -> tuple[str, str | None]:
    page, token = account["external_id"], account["token"]
    async with httpx.AsyncClient(timeout=TIMEOUT) as c:
        if post["kind"] == "video":
            try:
                vid = await _fb_reel(c, page, token, post, media_urls[0])
                url = f"https://www.facebook.com/reel/{vid}"
            except PublishError as reel_err:
                # Not every video qualifies as a reel (length / aspect ratio): fall back to a regular video post.
                try:
                    r = await c.post(
                        f"{GRAPH}/{page}/videos",
                        data={
                            "file_url": media_urls[0],
                            "description": post["caption"],
                            "access_token": token,
                        },
                    )
                    vid = _check(r, "פייסבוק וידאו")["id"]
                    url = f"https://www.facebook.com/{page}/videos/{vid}"
                except PublishError as video_err:
                    raise PublishError(f"{reel_err} | גיבוי כווידאו רגיל נכשל: {video_err}")
            if live:
                live(url)
            return url, (await _fb_cover(c, vid, token, cover) if cover else None)
        if len(media_urls) == 1:
            r = await c.post(
                f"{GRAPH}/{page}/photos",
                data={"url": media_urls[0], "caption": post["caption"], "access_token": token},
            )
            d = _check(r, "פייסבוק תמונה")
            return f"https://www.facebook.com/{d.get('post_id') or d['id']}", None
        ids = []
        for u in media_urls:
            r = await c.post(
                f"{GRAPH}/{page}/photos",
                data={"url": u, "published": "false", "access_token": token},
            )
            ids.append(_check(r, "פייסבוק העלאת תמונה")["id"])
        data = {"message": post["caption"], "access_token": token}
        for i, pid in enumerate(ids):
            data[f"attached_media[{i}]"] = json.dumps({"media_fbid": pid})
        r = await c.post(f"{GRAPH}/{page}/feed", data=data)
        return f"https://www.facebook.com/{_check(r, 'פייסבוק פוסט')['id']}", None


async def _fb_cover(c, video_id, token, cover: Path) -> str | None:
    """Set the cover as the video's preferred thumbnail. The video is already public, so this never raises."""
    try:
        r = await c.post(
            f"{GRAPH}/{video_id}/thumbnails",
            data={"is_preferred": "true", "access_token": token},
            files={"source": ("cover.jpg", cover.read_bytes(), "image/jpeg")},
        )
        _check(r, "פייסבוק קאבר")
        return None
    except Exception as e:  # noqa: BLE001
        return (
            f"הסרטון עלה, אבל הקאבר לא הוגדר בפייסבוק ({_why(e)}). "
            "אם זו שגיאת הרשאה, ראה README: קאבר בפייסבוק."
        )


async def _fb_reel(c, page, token, post, url) -> str:
    """Publish a reel and return its video id."""
    r = await c.post(
        f"{GRAPH}/{page}/video_reels", data={"upload_phase": "start", "access_token": token}
    )
    d = _check(r, "פייסבוק ריל (התחלה)")
    video_id, upload_url = d["video_id"], d["upload_url"]
    r = await c.post(upload_url, headers={"Authorization": f"OAuth {token}", "file_url": url})
    _check(r, "פייסבוק ריל (העלאה)")
    r = await c.post(
        f"{GRAPH}/{page}/video_reels",
        data={
            "upload_phase": "finish",
            "video_id": video_id,
            "video_state": "PUBLISHED",
            "description": post["caption"],
            "access_token": token,
        },
    )
    _check(r, "פייסבוק ריל (סיום)")
    # Processing is asynchronous; watch it briefly so a rejected reel is reported instead of silently lost.
    for _ in range(36):
        await asyncio.sleep(POLL_SECONDS)
        r = await c.get(f"{GRAPH}/{video_id}", params={"fields": "status", "access_token": token})
        if r.status_code >= 400:
            break
        st = (r.json().get("status") or {})
        vs = st.get("video_status")
        if vs == "error":
            phases = [st.get(k, {}) for k in ("uploading_phase", "processing_phase", "publishing_phase")]
            errs = [json.dumps(p.get("errors") or p.get("error"), ensure_ascii=False) for p in phases if p.get("errors") or p.get("error")]
            raise PublishError("פייסבוק ריל נדחה בעיבוד: " + ("; ".join(errs) or "ללא פירוט"))
        if vs in ("ready", "published") or (st.get("publishing_phase") or {}).get("status") == "complete":
            break
    return video_id


# --------------------------------------------------------------- Instagram

async def _ig_wait(c, container_id, token, what):
    for _ in range(120):
        r = await c.get(
            f"{GRAPH}/{container_id}", params={"fields": "status_code,status", "access_token": token}
        )
        d = _check(r, what)
        code = d.get("status_code")
        if code == "FINISHED":
            return
        if code in ("ERROR", "EXPIRED"):
            raise PublishError(f"{what}: {d.get('status') or code}")
        await asyncio.sleep(POLL_SECONDS)
    raise PublishError(f"{what}: העיבוד באינסטגרם לא הסתיים בזמן")


async def publish_instagram(
    account: dict, post: dict, media_urls: list[str], cover_url: str | None = None
) -> tuple[str, str | None]:
    ig, token = account["external_id"], account["token"]
    async with httpx.AsyncClient(timeout=TIMEOUT) as c:
        opts = json.loads(post.get("options") or "{}")
        alts = opts.get("alt_texts") or []
        alt = lambda i: {"alt_text": alts[i][:1000]} if i < len(alts) and alts[i] else {}
        if post["kind"] == "video":
            base = {"media_type": "REELS", "video_url": media_urls[0], "caption": post["caption"], "access_token": token}
            if cover_url:
                # The image shown on the profile grid and the Reels tab. Instagram only takes it here, at creation.
                base["cover_url"] = cover_url
            trial = opts.get("ig_trial")
            if trial:
                # Trial Reel: shown to non-followers first. Instagram may refuse share_to_feed alongside it,
                # so try once with and once without - and never fall back to a regular reel.
                extra = {"trial_params": json.dumps({"graduation_strategy": trial})}
                r = await c.post(f"{GRAPH}/{ig}/media", data={**base, **extra, "share_to_feed": "true"})
                try:
                    container = _check(r, "אינסטגרם Trial Reel")["id"]
                except PublishError:
                    r = await c.post(f"{GRAPH}/{ig}/media", data={**base, **extra})
                    try:
                        container = _check(r, "אינסטגרם Trial Reel")["id"]
                    except PublishError as e:
                        raise PublishError(f"{e}. לא פורסם כריל רגיל, כי הפוסט הוגדר כ-Trial Reel בלבד.")
            else:
                r = await c.post(f"{GRAPH}/{ig}/media", data={**base, "share_to_feed": "true"})
                container = _check(r, "אינסטגרם ריל")["id"]
        elif len(media_urls) == 1:
            r = await c.post(
                f"{GRAPH}/{ig}/media",
                data={"image_url": media_urls[0], "caption": post["caption"], "access_token": token, **alt(0)},
            )
            container = _check(r, "אינסטגרם תמונה")["id"]
        else:
            if len(media_urls) > 10:
                raise PublishError("אינסטגרם: קרוסלה מוגבלת ל-10 תמונות")
            children = []
            for i, u in enumerate(media_urls):
                r = await c.post(
                    f"{GRAPH}/{ig}/media",
                    data={"image_url": u, "is_carousel_item": "true", "access_token": token, **alt(i)},
                )
                children.append(_check(r, "אינסטגרם פריט קרוסלה")["id"])
            for ch in children:
                await _ig_wait(c, ch, token, "אינסטגרם פריט קרוסלה")
            r = await c.post(
                f"{GRAPH}/{ig}/media",
                data={
                    "media_type": "CAROUSEL",
                    "children": ",".join(children),
                    "caption": post["caption"],
                    "access_token": token,
                },
            )
            container = _check(r, "אינסטגרם קרוסלה")["id"]
        await _ig_wait(c, container, token, "אינסטגרם עיבוד")
        r = await c.post(
            f"{GRAPH}/{ig}/media_publish", data={"creation_id": container, "access_token": token}
        )
        media_id = _check(r, "אינסטגרם פרסום")["id"]
        r = await c.get(f"{GRAPH}/{media_id}", params={"fields": "permalink", "access_token": token})
        try:
            return r.json().get("permalink") or f"instagram:{media_id}", None
        except Exception:
            return f"instagram:{media_id}", None


# ----------------------------------------------------------------- YouTube

async def _google_access_token(c, refresh_token: str) -> str:
    r = await c.post(
        GOOGLE_TOKEN_URL,
        data={
            "client_id": db.get_setting("google_client_id"),
            "client_secret": db.get_setting("google_client_secret"),
            "refresh_token": refresh_token,
            "grant_type": "refresh_token",
        },
    )
    d = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
    if r.status_code >= 400 or "access_token" not in d:
        desc = d.get("error_description") or d.get("error") or r.text[:200]
        raise PublishError(f"יוטיוב: חידוש ההרשאה נכשל ({desc}). חבר מחדש את הערוץ.")
    return d["access_token"]


async def _file_chunks(path: Path, size=1024 * 1024):
    with open(path, "rb") as f:
        while True:
            chunk = await asyncio.to_thread(f.read, size)
            if not chunk:
                return
            yield chunk


async def _yt_cover(c, access: str, video_id: str, cover: Path) -> str | None:
    """Set the cover as the custom thumbnail. The video is already public, so this never raises."""
    auth = {"Authorization": f"Bearer {access}"}
    try:
        # YouTube asks to wait until processing has finished, or a Short may not take the thumbnail.
        ready = False
        for _ in range(60):
            r = await c.get(f"{YT_API}/videos", params={"part": "processingDetails", "id": video_id}, headers=auth)
            items = _check(r, "יוטיוב (בדיקת עיבוד)").get("items") or []
            state = ((items[0].get("processingDetails") or {}).get("processingStatus")) if items else None
            if state == "succeeded":
                ready = True
                break
            if state in ("failed", "terminated"):
                return "הסרטון עלה, אבל יוטיוב לא סיים לעבד אותו ולכן הקאבר לא הוגדר."
            await asyncio.sleep(POLL_SECONDS)
        r = await c.post(
            YT_THUMB_URL,
            params={"videoId": video_id, "uploadType": "media"},
            headers={**auth, "Content-Type": "image/jpeg"},
            content=cover.read_bytes(),
        )
        _check(r, "יוטיוב קאבר")
        return None if ready else "הקאבר נשלח ליוטיוב לפני שעיבוד הסרטון הסתיים, וייתכן שלא הוחל."
    except Exception as e:  # noqa: BLE001
        return f"הסרטון עלה, אבל הקאבר לא הוגדר ביוטיוב ({_why(e)})."


async def publish_youtube(
    account: dict, post: dict, media_paths: list[Path], cover: Path | None = None, live=None
) -> tuple[str, str | None]:
    if post["kind"] != "video":
        raise PublishError("יוטיוב: אפשר להעלות רק וידאו")
    path = media_paths[0]
    size = path.stat().st_size
    title = (post["yt_title"] or post["caption"].split("\n")[0] or "Video").strip()[:100]
    opts = json.loads(post.get("options") or "{}")
    snippet = {"title": title, "description": post["caption"][:5000], "categoryId": str(opts.get("yt_category") or "22")}
    if opts.get("yt_tags"):
        snippet["tags"] = [str(t) for t in opts["yt_tags"]][:30]
    body = {
        "snippet": snippet,
        "status": {"privacyStatus": "public", "selfDeclaredMadeForKids": False},
    }
    async with httpx.AsyncClient(timeout=httpx.Timeout(900.0, connect=30.0)) as c:
        access = await _google_access_token(c, account["token"])
        r = await c.post(
            YT_UPLOAD_URL,
            params={"uploadType": "resumable", "part": "snippet,status"},
            headers={
                "Authorization": f"Bearer {access}",
                "X-Upload-Content-Type": "video/*",
                "X-Upload-Content-Length": str(size),
            },
            json=body,
        )
        if r.status_code >= 400 or "location" not in r.headers:
            _check(r, "יוטיוב (פתיחת העלאה)")
            raise PublishError("יוטיוב: לא התקבלה כתובת העלאה")
        r = await c.put(
            r.headers["location"],
            headers={"Content-Type": "video/*", "Content-Length": str(size)},
            content=_file_chunks(path),
        )
        d = _check(r, "יוטיוב (העלאה)")
        status = (d.get("status") or {}).get("privacyStatus")
        url = f"https://youtu.be/{d['id']}"
        notes = []
        if status and status != "public":
            # Uploaded, but YouTube did not make it public - surface that instead of reporting plain success.
            notes.append(f"הסרטון עלה אבל יוטיוב סימן אותו כ-{status} ולא כציבורי.")
        if live:
            live(url)
        if cover:
            notes.append(await _yt_cover(c, access, d["id"], cover))
        return url, " ".join(n for n in notes if n) or None
