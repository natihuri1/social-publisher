"""Background loop: publishes due targets, retries failures, cleans up media."""
import asyncio
import json
import logging
import shutil
from datetime import datetime, timedelta, timezone

from . import db, publishers

log = logging.getLogger("scheduler")
MAX_ATTEMPTS = 3
_running: set[int] = set()
public_url = ""  # set by main at startup


def _iso(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def media_urls(post: dict) -> list[str]:
    return [f"{public_url}/m/{post['media_token']}/{m['file']}" for m in json.loads(post["media"])]


def media_paths(post: dict):
    return [db.MEDIA_DIR / post["media_token"] / m["file"] for m in json.loads(post["media"])]


def cover_name(post: dict) -> str | None:
    return json.loads(post.get("options") or "{}").get("cover")


def recover_interrupted() -> None:
    # A target that already has its link went live before the restart; only a best-effort extra (the cover) was cut short.
    db.ex(
        "UPDATE targets SET status='published', error=? WHERE status='processing' AND result_url IS NOT NULL",
        ("השרת הופעל מחדש אחרי שהפוסט עלה, לפני שהקאבר הוגדר. בדוק את הקאבר בעמוד.",),
    )
    # A restart mid-publish leaves the outcome unknown; fail loudly rather than risk a duplicate post.
    db.ex(
        "UPDATE targets SET status='failed', error=? WHERE status='processing'",
        ("השרת הופעל מחדש באמצע הפרסום. בדוק בעמוד אם הפוסט עלה לפני שאתה מנסה שוב.",),
    )


async def _publish_target(target_id: int) -> None:
    try:
        t = db.one("SELECT * FROM targets WHERE id=?", (target_id,))
        post = db.one("SELECT * FROM posts WHERE id=?", (t["post_id"],))
        account = db.one("SELECT * FROM accounts WHERE id=?", (t["account_id"],))
        if post["media_deleted"]:
            raise publishers.PublishError("קובצי המדיה כבר נמחקו. צור את הפוסט מחדש.")
        cover = cover_name(post)
        cover_path = db.MEDIA_DIR / post["media_token"] / cover if cover else None
        cover_url = f"{public_url}/m/{post['media_token']}/{cover}" if cover else None

        def live(link: str) -> None:
            # Record the link as soon as the post is public, so nothing after this point can cause a second upload.
            db.ex(
                "UPDATE targets SET result_url=?, published_at=? WHERE id=?",
                (link, db.now_iso(), target_id),
            )

        if account["platform"] == "facebook":
            url, note = await publishers.publish_facebook(account, post, media_urls(post), cover_path, live)
        elif account["platform"] == "instagram":
            url, note = await publishers.publish_instagram(account, post, media_urls(post), cover_url)
        else:
            url, note = await publishers.publish_youtube(account, post, media_paths(post), cover_path, live)
        db.ex(
            "UPDATE targets SET status='published', result_url=?, error=?, published_at=COALESCE(published_at, ?) WHERE id=?",
            (url, note, db.now_iso(), target_id),
        )
    except Exception as e:  # noqa: BLE001 - every failure must land in the board, not in a dead task
        msg = str(e) if isinstance(e, publishers.PublishError) else f"{type(e).__name__}: {e}"
        log.warning("target %s failed: %s", target_id, msg)
        if (db.one("SELECT result_url FROM targets WHERE id=?", (target_id,)) or {}).get("result_url"):
            # Already public: never retry, a retry would post it twice.
            db.ex(
                "UPDATE targets SET status='published', error=? WHERE id=?",
                (f"הפוסט עלה, אבל שלב אחרי הפרסום נכשל: {msg}"[:1000], target_id),
            )
            return
        t = db.one("SELECT attempts FROM targets WHERE id=?", (target_id,))
        attempts = (t["attempts"] if t else 0) + 1
        if attempts >= MAX_ATTEMPTS:
            db.ex(
                "UPDATE targets SET status='failed', attempts=?, error=? WHERE id=?",
                (attempts, msg[:1000], target_id),
            )
        else:
            nxt = _iso(datetime.now(timezone.utc) + timedelta(minutes=5 * attempts))
            db.ex(
                "UPDATE targets SET status='pending', attempts=?, error=?, next_try_at=? WHERE id=?",
                (attempts, msg[:1000], nxt, target_id),
            )
    finally:
        _running.discard(target_id)


def cleanup_media() -> None:
    week_ago = _iso(datetime.now(timezone.utc) - timedelta(days=7))
    rows = db.q(
        """SELECT p.id, p.media_token, p.scheduled_at,
                  SUM(t.status IN ('pending','processing')) AS open_n,
                  SUM(t.status='failed') AS failed_n
           FROM posts p LEFT JOIN targets t ON t.post_id=p.id
           WHERE p.media_deleted=0 GROUP BY p.id"""
    )
    for r in rows:
        if r["open_n"]:
            continue
        # Fully published -> delete now. Failed ones keep their media a week so a retry stays possible.
        if not r["failed_n"] or r["scheduled_at"] < week_ago:
            shutil.rmtree(db.MEDIA_DIR / r["media_token"], ignore_errors=True)
            db.ex("UPDATE posts SET media_deleted=1 WHERE id=?", (r["id"],))


async def tick() -> None:
    now = db.now_iso()
    due = db.q(
        """SELECT t.id FROM targets t JOIN posts p ON p.id=t.post_id
           WHERE t.status='pending' AND p.scheduled_at<=?
             AND (t.next_try_at IS NULL OR t.next_try_at<=?)
           ORDER BY p.scheduled_at LIMIT 20""",
        (now, now),
    )
    for row in due:
        if row["id"] in _running:
            continue
        _running.add(row["id"])
        db.ex("UPDATE targets SET status='processing' WHERE id=?", (row["id"],))
        asyncio.create_task(_publish_target(row["id"]))
    cleanup_media()


async def run(interval: float = 20.0) -> None:
    recover_interrupted()
    while True:
        try:
            await tick()
        except Exception:  # noqa: BLE001
            log.exception("scheduler tick failed")
        await asyncio.sleep(interval)
