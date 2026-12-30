import json
import os
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path

DATA_DIR = Path(os.environ.get("DATA_DIR", "./data"))
MEDIA_DIR = DATA_DIR / "media"
DB_PATH = DATA_DIR / "publisher.db"

_lock = threading.RLock()
_conn = None

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS accounts (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  platform TEXT NOT NULL,
  external_id TEXT NOT NULL,
  name TEXT NOT NULL,
  brand TEXT NOT NULL,
  token TEXT NOT NULL,
  extra TEXT NOT NULL DEFAULT '{}',
  created_at TEXT NOT NULL,
  UNIQUE(platform, external_id)
);
CREATE TABLE IF NOT EXISTS posts (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  kind TEXT NOT NULL,
  caption TEXT NOT NULL DEFAULT '',
  yt_title TEXT NOT NULL DEFAULT '',
  media TEXT NOT NULL DEFAULT '[]',
  media_token TEXT NOT NULL,
  scheduled_at TEXT NOT NULL,
  created_at TEXT NOT NULL,
  media_deleted INTEGER NOT NULL DEFAULT 0,
  options TEXT NOT NULL DEFAULT '{}'
);
CREATE TABLE IF NOT EXISTS targets (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  post_id INTEGER NOT NULL REFERENCES posts(id) ON DELETE CASCADE,
  account_id INTEGER NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
  status TEXT NOT NULL DEFAULT 'pending',
  attempts INTEGER NOT NULL DEFAULT 0,
  next_try_at TEXT,
  error TEXT,
  result_url TEXT,
  published_at TEXT
);
CREATE TABLE IF NOT EXISTS insights (
  account_id INTEGER NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
  media_id TEXT NOT NULL,
  published_at TEXT NOT NULL,
  data TEXT NOT NULL,
  fetched_at TEXT NOT NULL,
  PRIMARY KEY (account_id, media_id)
);
CREATE TABLE IF NOT EXISTS insights_state (
  account_id INTEGER PRIMARY KEY REFERENCES accounts(id) ON DELETE CASCADE,
  checked_at TEXT NOT NULL,
  error TEXT
);
CREATE INDEX IF NOT EXISTS idx_targets_status ON targets(status);
CREATE INDEX IF NOT EXISTS idx_posts_sched ON posts(scheduled_at);
"""


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def conn() -> sqlite3.Connection:
    global _conn
    if _conn is None:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        MEDIA_DIR.mkdir(parents=True, exist_ok=True)
        _conn = sqlite3.connect(DB_PATH, check_same_thread=False, isolation_level=None)
        _conn.row_factory = sqlite3.Row
        _conn.execute("PRAGMA journal_mode=WAL")
        _conn.execute("PRAGMA foreign_keys=ON")
        _conn.executescript(SCHEMA)
        # Databases created before per-post options existed get the column added in place.
        if "options" not in [r[1] for r in _conn.execute("PRAGMA table_info(posts)")]:
            _conn.execute("ALTER TABLE posts ADD COLUMN options TEXT NOT NULL DEFAULT '{}'")
    return _conn


def q(sql: str, params=()) -> list[dict]:
    with _lock:
        return [dict(r) for r in conn().execute(sql, params).fetchall()]


def one(sql: str, params=()) -> dict | None:
    rows = q(sql, params)
    return rows[0] if rows else None


def ex(sql: str, params=()) -> int:
    with _lock:
        cur = conn().execute(sql, params)
        return cur.lastrowid if sql.lstrip().upper().startswith("INSERT") else cur.rowcount


def get_setting(key: str, default: str = "") -> str:
    row = one("SELECT value FROM settings WHERE key=?", (key,))
    return row["value"] if row else default


def set_setting(key: str, value: str) -> None:
    ex(
        "INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, value),
    )


def upsert_account(platform, external_id, name, token, extra=None, brand=None) -> int:
    existing = one(
        "SELECT id FROM accounts WHERE platform=? AND external_id=?", (platform, external_id)
    )
    extra_s = json.dumps(extra or {}, ensure_ascii=False)
    if existing:
        ex(
            "UPDATE accounts SET name=?, token=?, extra=? WHERE id=?",
            (name, token, extra_s, existing["id"]),
        )
        return existing["id"]
    return ex(
        "INSERT INTO accounts(platform,external_id,name,brand,token,extra,created_at) VALUES(?,?,?,?,?,?,?)",
        (platform, external_id, name, brand or name, token, extra_s, now_iso()),
    )
