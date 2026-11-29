"""Tiny SQLite layer. No ORM, no drama."""
import json
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

SCHEMA = """
CREATE TABLE IF NOT EXISTS profiles (
    id INTEGER PRIMARY KEY,
    name TEXT UNIQUE NOT NULL,
    max_height INTEGER,                 -- NULL = best available
    container TEXT NOT NULL DEFAULT 'mp4',
    audio_only INTEGER NOT NULL DEFAULT 0,
    audio_format TEXT NOT NULL DEFAULT 'm4a',
    subtitles INTEGER NOT NULL DEFAULT 0,
    subtitle_langs TEXT NOT NULL DEFAULT 'en',
    sponsorblock TEXT NOT NULL DEFAULT ''  -- comma list of categories to cut
);

CREATE TABLE IF NOT EXISTS subscriptions (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    url TEXT UNIQUE NOT NULL,
    kind TEXT NOT NULL DEFAULT 'channel',   -- channel | playlist
    remote_id TEXT,
    folder TEXT NOT NULL,
    profile_id INTEGER REFERENCES profiles(id) ON DELETE SET NULL,
    enabled INTEGER NOT NULL DEFAULT 1,
    check_interval INTEGER NOT NULL DEFAULT 60,   -- minutes
    backfill INTEGER NOT NULL DEFAULT 5,          -- -1 = everything, 0 = only new
    title_include TEXT NOT NULL DEFAULT '',
    title_exclude TEXT NOT NULL DEFAULT '',
    min_duration INTEGER NOT NULL DEFAULT 0,      -- seconds, 0 = off
    max_duration INTEGER NOT NULL DEFAULT 0,
    retention_days INTEGER NOT NULL DEFAULT 0,    -- 0 = keep forever
    thumbnail TEXT,
    description TEXT,
    last_checked TEXT,
    last_error TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS videos (
    id INTEGER PRIMARY KEY,
    sub_id INTEGER NOT NULL REFERENCES subscriptions(id) ON DELETE CASCADE,
    yt_id TEXT NOT NULL,
    title TEXT,
    url TEXT,
    duration INTEGER,
    upload_date TEXT,
    thumbnail TEXT,
    status TEXT NOT NULL,   -- wanted|downloading|done|failed|ignored|skipped|deleted
    progress REAL NOT NULL DEFAULT 0,
    speed TEXT,
    eta TEXT,
    file_path TEXT,
    file_size INTEGER,
    error TEXT,
    attempts INTEGER NOT NULL DEFAULT 0,
    discovered_at TEXT NOT NULL,
    downloaded_at TEXT,
    UNIQUE (sub_id, yt_id)
);
CREATE INDEX IF NOT EXISTS idx_videos_status ON videos(status);

CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY,
    ts TEXT NOT NULL,
    level TEXT NOT NULL,     -- info | success | warning | error
    kind TEXT NOT NULL,      -- grabbed | downloaded | failed | refreshed | deleted | ...
    message TEXT NOT NULL,
    sub_id INTEGER,
    video_id INTEGER
);
CREATE INDEX IF NOT EXISTS idx_events_ts ON events(ts);

CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""

DEFAULT_SETTINGS: dict[str, Any] = {
    "concurrent_downloads": 2,
    "naming_style": "season_year",   # season_year | date
    "default_check_interval": 60,
    "initial_scan_limit": 200,
    "refresh_scan_limit": 50,
    "max_attempts": 3,
    "rate_limit": "",                # e.g. "5M"; empty = unlimited
    "write_nfo": True,
    "write_thumbnails": True,
    "use_cookies": False,
}

DEFAULT_PROFILES = [
    dict(name="Best", max_height=None, container="mkv"),
    dict(name="1080p", max_height=1080, container="mp4"),
    dict(name="720p (space saver)", max_height=720, container="mp4"),
    dict(name="Audio only", audio_only=1, audio_format="m4a"),
]


def now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class DB:
    def __init__(self, path: Path | str):
        self.path = str(path)
        self._lock = threading.RLock()
        self.conn = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA foreign_keys=ON")
        self.conn.executescript(SCHEMA)
        self._seed()

    # -- primitives ---------------------------------------------------------
    def execute(self, sql: str, params: Iterable = ()) -> sqlite3.Cursor:
        with self._lock:
            return self.conn.execute(sql, tuple(params))

    def one(self, sql: str, params: Iterable = ()) -> dict | None:
        with self._lock:
            row = self.conn.execute(sql, tuple(params)).fetchone()
        return dict(row) if row else None

    def all(self, sql: str, params: Iterable = ()) -> list[dict]:
        with self._lock:
            return [dict(r) for r in self.conn.execute(sql, tuple(params)).fetchall()]

    def insert(self, table: str, data: dict) -> int:
        cols = ", ".join(data)
        qs = ", ".join("?" for _ in data)
        return self.execute(f"INSERT INTO {table} ({cols}) VALUES ({qs})", data.values()).lastrowid

    def update(self, table: str, row_id: int, data: dict) -> None:
        if not data:
            return
        sets = ", ".join(f"{k} = ?" for k in data)
        self.execute(f"UPDATE {table} SET {sets} WHERE id = ?", [*data.values(), row_id])

    # -- seed ---------------------------------------------------------------
    def _seed(self) -> None:
        if not self.one("SELECT id FROM profiles LIMIT 1"):
            for p in DEFAULT_PROFILES:
                self.insert("profiles", p)
        for k, v in DEFAULT_SETTINGS.items():
            self.execute("INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)", (k, json.dumps(v)))

    # -- settings -----------------------------------------------------------
    def settings(self) -> dict[str, Any]:
        out = dict(DEFAULT_SETTINGS)
        for r in self.all("SELECT key, value FROM settings"):
            out[r["key"]] = json.loads(r["value"])
        return out

    def setting(self, key: str) -> Any:
        return self.settings().get(key)

    def set_settings(self, values: dict[str, Any]) -> None:
        for k, v in values.items():
            if k not in DEFAULT_SETTINGS:
                raise KeyError(k)
            self.execute(
                "INSERT INTO settings (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (k, json.dumps(v)),
            )

    # -- events -------------------------------------------------------------
    def log(self, level: str, kind: str, message: str, sub_id: int | None = None,
            video_id: int | None = None) -> None:
        self.insert("events", dict(ts=now(), level=level, kind=kind, message=message,
                                   sub_id=sub_id, video_id=video_id))
