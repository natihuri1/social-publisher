"""Reads how published posts perform, straight from the Meta and YouTube APIs. Read-only.

Posts are listed from each account itself, not from our own queue, so content that was published
before this system existed (or by hand) shows up too. Results are cached in the `insights` table.
"""
import asyncio
import json
import logging
from datetime import datetime, timedelta, timezone

import httpx

from . import db, publishers
from .publishers import GRAPH, YT_API, PublishError, _check

log = logging.getLogger("insights")
MAX_POSTS = 100      # per account and refresh
MAX_DAYS = 90
STALE_MINUTES = 180
METRICS = ("views", "reach", "likes", "comments", "shares", "saves", "avg_watch_s", "skip_pct")
IG_COMMON = ["reach", "views", "saved", "shares"]
IG_REEL = IG_COMMON + ["ig_reels_avg_watch_time"]
NEEDS_META = "חסרה הרשאת נתונים. בלשונית \"חשבונות\" לחץ \"חבר מחדש עם נתונים\"."
_locks: dict[int, asyncio.Lock] = {}


def _utc(value: str) -> datetime:
    value = value.replace("Z", "+00:00")
    if len(value) > 5 and value[-5] in "+-" and value[-3] != ":":
        value = value[:-2] + ":" + value[-2:]  # Meta sends +0000
    return datetime.fromisoformat(value).astimezone(timezone.utc)


def _iso(d: datetime) -> str:
    return d.strftime("%Y-%m-%dT%H:%M:%SZ")


def _values(data: dict) -> dict:
    """Flatten an insights answer to {metric: value}."""
    out = {}
    for m in data.get("data") or []:
        vals = m.get("values") or []
        v = vals[0].get("value") if vals else (m.get("total_value") or {}).get("value")
        if v is not None:
            out[m["name"]] = v
    return out


def _total(v):
    return sum(x for x in v.values() if isinstance(x, (int, float))) if isinstance(v, dict) else v


def _row(media_id, kind, title, url, published: datetime, **metrics) -> dict:
    return {
        "media_id": str(media_id), "kind": kind, "title": (title or "").strip()[:200], "url": url or "",
        "published_at": _iso(published), **{k: metrics.get(k) for k in METRICS},
    }


def _is_permission(e: Exception) -> bool:
    s = str(e).lower()
    return any(x in s for x in ("permission", "(code 10)", "(code 200)", "(code 283)"))


async def _pages(c, url, params, since: datetime, date_key: str) -> list[dict]:
    """Newest-first listing, followed until it passes `since` or MAX_POSTS."""
    out = []
    while url and len(out) < MAX_POSTS:
        d = _check(await c.get(url, params=params), "Meta (רשימת פוסטים)")
        items = d.get("data") or []
        out += [i for i in items if i.get(date_key) and _utc(i[date_key]) >= since]
        # A pinned post can sit out of order at the top, so stop only when the page's last item is too old.
        if not items or (items[-1].get(date_key) and _utc(items[-1][date_key]) < since):
            break
        url, params = (d.get("paging") or {}).get("next"), None
    return out[:MAX_POSTS]


async def _each(items: list, fn) -> tuple[list[dict], list[Exception]]:
    """Run fn over items, five at a time. fn returns (row, problem or None)."""
    sem = asyncio.Semaphore(5)

    async def guarded(i):
        async with sem:
            return await fn(i)

    done = await asyncio.gather(*(guarded(i) for i in items))
    return [r for r, _ in done], [e for _, e in done if e]


async def _instagram(c, acc: dict, since: datetime):
    tok = acc["token"]
    items = await _pages(
        c, f"{GRAPH}/{acc['external_id']}/media",
        {"fields": "id,caption,media_type,media_product_type,permalink,timestamp,like_count,comments_count",
         "limit": "50", "access_token": tok}, since, "timestamp",
    )

    async def ask(media_id, metrics):
        r = await c.get(f"{GRAPH}/{media_id}/insights", params={"metric": ",".join(metrics), "access_token": tok})
        return _values(_check(r, "אינסטגרם נתונים"))

    async def one(m):
        reel, v, problem = m.get("media_product_type") == "REELS", {}, None
        try:
            v = await ask(m["id"], IG_REEL if reel else IG_COMMON)
        except (PublishError, httpx.HTTPError) as e:
            problem = e
        if reel and not problem:
            # Asked for separately: Meta marks it as in development, and one refused metric fails a whole request.
            try:
                v.update(await ask(m["id"], ["reels_skip_rate"]))
            except (PublishError, httpx.HTTPError):
                pass
        watch, skip = v.get("ig_reels_avg_watch_time"), v.get("reels_skip_rate")
        if skip is not None:
            skip = round(skip * 100 if skip <= 1 else skip, 1)
        kind = "reel" if reel else {"CAROUSEL_ALBUM": "carousel", "VIDEO": "video"}.get(m.get("media_type"), "image")
        return _row(
            m["id"], kind, m.get("caption"), m.get("permalink"), _utc(m["timestamp"]),
            views=v.get("views"), reach=v.get("reach"), likes=m.get("like_count"), comments=m.get("comments_count"),
            shares=v.get("shares"), saves=v.get("saved"),
            avg_watch_s=round(watch / 1000, 1) if watch is not None else None, skip_pct=skip,
        ), problem

    return await _each(items, one)


async def _facebook(c, acc: dict, since: datetime):
    page, tok = acc["external_id"], acc["token"]
    reels = await _pages(
        c, f"{GRAPH}/{page}/video_reels",
        {"fields": "id,description,created_time,permalink_url", "limit": "50", "access_token": tok}, since, "created_time",
    )
    posts = await _pages(
        c, f"{GRAPH}/{page}/posts",
        {"fields": "id,message,created_time,permalink_url,shares", "limit": "50", "access_token": tok}, since, "created_time",
    )
    # Reels also appear among the posts; they are measured once, as reels.
    posts = [p for p in posts if "/reel/" not in (p.get("permalink_url") or "")]

    async def reel(m):
        v, problem = {}, None
        try:
            # No metric list: Meta then returns every metric it still supports, so a retired one cannot break this.
            v = _values(_check(await c.get(f"{GRAPH}/{m['id']}/video_insights", params={"access_token": tok}), "פייסבוק נתוני ריל"))
        except (PublishError, httpx.HTTPError) as e:
            problem = e
        social = v.get("post_video_social_actions") if isinstance(v.get("post_video_social_actions"), dict) else {}
        watch = v.get("post_video_avg_time_watched")
        views = v.get("fb_reels_total_plays", v.get("blue_reels_play_count", v.get("post_media_view")))
        url = m.get("permalink_url") or f"/reel/{m['id']}"
        return _row(
            m["id"], "reel", m.get("description"), "https://www.facebook.com" + url if url.startswith("/") else url,
            _utc(m["created_time"]), views=views,
            reach=v.get("post_total_media_view_unique", v.get("post_impressions_unique")),
            likes=_total(v.get("post_video_likes_by_reaction_type")),
            comments=social.get("COMMENT", 0 if social else None), shares=social.get("SHARE", 0 if social else None),
            avg_watch_s=round(watch / 1000, 1) if watch is not None else None,
        ), problem

    async def post(m):
        v, problem = {}, None
        try:
            r = await c.get(f"{GRAPH}/{m['id']}/insights", params={
                "metric": "post_media_view,post_total_media_view_unique,post_reactions_by_type_total",
                "period": "lifetime", "access_token": tok})
            v = _values(_check(r, "פייסבוק נתוני פוסט"))
        except (PublishError, httpx.HTTPError) as e:
            problem = e
        return _row(
            m["id"], "post", m.get("message"), m.get("permalink_url"), _utc(m["created_time"]),
            views=v.get("post_media_view"), reach=v.get("post_total_media_view_unique"),
            likes=_total(v.get("post_reactions_by_type_total")), shares=(m.get("shares") or {}).get("count", 0),
        ), problem

    r1, e1 = await _each(reels, reel)
    r2, e2 = await _each(posts, post)
    return r1 + r2, e1 + e2


async def _youtube(c, acc: dict, since: datetime):
    """Public counters only. They need no permission beyond the one the channel was connected with."""
    auth = {"Authorization": f"Bearer {await publishers._google_access_token(c, acc['token'])}"}

    async def get(path, **params):
        return _check(await c.get(f"{YT_API}/{path}", params=params, headers=auth), "יוטיוב נתונים")

    ch = (await get("channels", part="contentDetails", id=acc["external_id"])).get("items") or []
    if not ch:
        return [], []
    uploads, ids, page = ch[0]["contentDetails"]["relatedPlaylists"]["uploads"], [], None
    while len(ids) < MAX_POSTS:
        d = await get("playlistItems", part="contentDetails", playlistId=uploads, maxResults="50", **({"pageToken": page} if page else {}))
        items = [i["contentDetails"] for i in d.get("items") or []]
        ids += [i["videoId"] for i in items]
        page = d.get("nextPageToken")
        if not page or (items and items[-1].get("videoPublishedAt") and _utc(items[-1]["videoPublishedAt"]) < since):
            break
    rows = []
    for n in range(0, len(ids), 50):
        for v in (await get("videos", part="snippet,statistics", id=",".join(ids[n:n + 50]))).get("items") or []:
            at, s = _utc(v["snippet"]["publishedAt"]), v.get("statistics") or {}
            if at < since:
                continue
            num = lambda k: int(s[k]) if k in s else None
            rows.append(_row(v["id"], "video", v["snippet"]["title"], f"https://youtu.be/{v['id']}", at,
                             views=num("viewCount"), likes=num("likeCount"), comments=num("commentCount")))
    return rows, []


FETCH = {"instagram": _instagram, "facebook": _facebook, "youtube": _youtube}


async def refresh_account(acc: dict, days: int = MAX_DAYS) -> None:
    """Fetch one account and cache it. Never raises: the reason for a failure is stored for the board."""
    since = datetime.now(timezone.utc) - timedelta(days=days)
    error = None
    async with _locks.setdefault(acc["id"], asyncio.Lock()):
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(45.0, connect=15.0)) as c:
                rows, problems = await FETCH[acc["platform"]](c, acc, since)
            now = db.now_iso()
            for r in rows:
                old = db.one("SELECT data FROM insights WHERE account_id=? AND media_id=?", (acc["id"], r["media_id"]))
                if old:
                    # A metric that could not be read this time keeps its last known value.
                    prev = json.loads(old["data"])
                    r.update({k: prev.get(k) for k in METRICS if r[k] is None})
                db.ex(
                    """INSERT INTO insights(account_id,media_id,published_at,data,fetched_at) VALUES(?,?,?,?,?)
                       ON CONFLICT(account_id,media_id) DO UPDATE SET
                         published_at=excluded.published_at, data=excluded.data, fetched_at=excluded.fetched_at""",
                    (acc["id"], r["media_id"], r["published_at"], json.dumps(r, ensure_ascii=False), now),
                )
            if problems:
                meta = acc["platform"] != "youtube" and any(_is_permission(e) for e in problems)
                error = NEEDS_META if meta else f"{len(problems)} פוסטים בלי נתונים: {publishers._why(problems[0])}"
        except Exception as e:  # noqa: BLE001
            error = NEEDS_META if acc["platform"] != "youtube" and _is_permission(e) else publishers._why(e)
            log.warning("insights for account %s failed: %s", acc["id"], type(e).__name__)
        db.ex(
            """INSERT INTO insights_state(account_id,checked_at,error) VALUES(?,?,?)
               ON CONFLICT(account_id) DO UPDATE SET checked_at=excluded.checked_at, error=excluded.error""",
            (acc["id"], db.now_iso(), (error or "")[:500] or None),
        )


async def report(brand: str, days: int = 30, refresh: bool = False) -> dict:
    """Every post of one brand from the last `days`, newest first, refreshed when the cache is old."""
    days = max(1, min(int(days), MAX_DAYS))
    accs = db.q("SELECT * FROM accounts WHERE lower(brand)=lower(?) ORDER BY platform", (brand,))
    states = {s["account_id"]: s for s in db.q("SELECT * FROM insights_state")}
    old = _iso(datetime.now(timezone.utc) - timedelta(minutes=STALE_MINUTES))
    due = [a for a in accs if refresh or a["id"] not in states or states[a["id"]]["checked_at"] < old]
    await asyncio.gather(*(refresh_account(a) for a in due))
    states = {s["account_id"]: s for s in db.q("SELECT * FROM insights_state")}
    since = _iso(datetime.now(timezone.utc) - timedelta(days=days))
    posts = []
    for a in accs:
        for r in db.q("SELECT data, fetched_at FROM insights WHERE account_id=? AND published_at>=?", (a["id"], since)):
            posts.append({"platform": a["platform"], **json.loads(r["data"]), "fetched_at": r["fetched_at"]})
    posts.sort(key=lambda p: p["published_at"], reverse=True)
    return {
        "channel": accs[0]["brand"] if accs else brand, "days": days,
        "accounts": [{"platform": a["platform"], "name": a["name"],
                      "checked_at": states.get(a["id"], {}).get("checked_at"),
                      "error": states.get(a["id"], {}).get("error")} for a in accs],
        "posts": posts,
    }
