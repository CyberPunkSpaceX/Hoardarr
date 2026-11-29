"""Scheduler + download queue. The bit that never sleeps (it sleeps 30s at a time)."""
from __future__ import annotations

import asyncio
import logging
import re
import shutil
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import config, library
from . import ytdl as ytdl_module
from .db import DB, now

log = logging.getLogger("hoardarr")

TICK_SECONDS = 30


def _parse_ts(s: str | None) -> datetime | None:
    if not s:
        return None
    return datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)


def passes_filters(sub: dict, entry: dict) -> tuple[bool, str]:
    title = entry.get("title") or ""
    if sub.get("title_include"):
        try:
            if not re.search(sub["title_include"], title, re.I):
                return False, "title didn't match include filter"
        except re.error:
            pass
    if sub.get("title_exclude"):
        try:
            if re.search(sub["title_exclude"], title, re.I):
                return False, "title matched exclude filter"
        except re.error:
            pass
    dur = entry.get("duration")
    if dur:
        if sub.get("min_duration") and dur < sub["min_duration"]:
            return False, "shorter than minimum duration"
        if sub.get("max_duration") and dur > sub["max_duration"]:
            return False, "longer than maximum duration"
    return True, ""


class Engine:
    def __init__(self, db: DB, yt=ytdl_module, media_dir: Path | None = None, tmp_dir: Path | None = None):
        self.db = db
        self.yt = yt
        self.media_dir = media_dir or config.MEDIA_DIR
        self.tmp_dir = tmp_dir or config.TMP_DIR
        self._wake = asyncio.Event()
        self._tasks: list[asyncio.Task] = []
        self._active: dict[int, asyncio.Task] = {}
        self._cancel: set[int] = set()
        self._refreshing: set[int] = set()

    # -- lifecycle ----------------------------------------------------------
    async def start(self) -> None:
        # anything "downloading" when we died gets another shot
        self.db.execute("UPDATE videos SET status='wanted', progress=0 WHERE status='downloading'")
        self._tasks = [asyncio.create_task(self._scheduler()), asyncio.create_task(self._dispatcher())]

    async def stop(self) -> None:
        for vid in list(self._active):
            self._cancel.add(vid)
        for t in self._tasks:
            t.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        if self._active:
            await asyncio.wait(list(self._active.values()), timeout=10)

    def poke(self) -> None:
        self._wake.set()

    @property
    def cookies(self) -> Path | None:
        return config.COOKIES_FILE if self.db.setting("use_cookies") else None

    # -- scheduler ----------------------------------------------------------
    def due_subscriptions(self) -> list[dict]:
        out = []
        t = datetime.now(timezone.utc)
        for s in self.db.all("SELECT * FROM subscriptions WHERE enabled = 1"):
            last = _parse_ts(s["last_checked"])
            if last is None or last + timedelta(minutes=max(5, s["check_interval"])) <= t:
                out.append(s)
        return out

    async def _scheduler(self) -> None:
        while True:
            try:
                for s in self.due_subscriptions():
                    await self.refresh(s["id"])
                await asyncio.to_thread(self.apply_retention)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("scheduler tick failed")
            await asyncio.sleep(TICK_SECONDS)

    async def refresh(self, sub_id: int) -> dict:
        if sub_id in self._refreshing:
            return {"status": "already refreshing"}
        self._refreshing.add(sub_id)
        try:
            result = await asyncio.to_thread(self.refresh_sync, sub_id)
        finally:
            self._refreshing.discard(sub_id)
        self.poke()
        return result

    def is_refreshing(self, sub_id: int) -> bool:
        return sub_id in self._refreshing

    def refresh_sync(self, sub_id: int) -> dict:
        sub = self.db.one("SELECT * FROM subscriptions WHERE id = ?", (sub_id,))
        if not sub:
            return {"status": "gone"}
        settings = self.db.settings()
        first = sub["last_checked"] is None
        backfill = sub["backfill"]
        if sub["kind"] == "playlist" or backfill == -1:
            limit = None  # playlists append at the end, so we need the whole thing
        else:
            limit = settings["initial_scan_limit"] if first else settings["refresh_scan_limit"]
            limit = max(limit, backfill)
        try:
            feed = self.yt.fetch_feed(sub["url"], limit, self.cookies)
        except Exception as e:  # noqa: BLE001
            msg = str(e).replace("ERROR: ", "")[:500]
            self.db.update("subscriptions", sub_id, {"last_checked": now(), "last_error": msg})
            self.db.log("error", "refresh", f"Couldn't check {sub['name']}: {msg}", sub_id)
            return {"status": "error", "error": msg}

        meta = feed["meta"]
        self.db.update("subscriptions", sub_id, {
            "last_checked": now(), "last_error": None,
            "remote_id": meta.get("remote_id") or sub["remote_id"],
            "thumbnail": meta.get("poster") or sub["thumbnail"],
            "description": sub["description"] or meta.get("description"),
        })
        sub = self.db.one("SELECT * FROM subscriptions WHERE id = ?", (sub_id,))
        try:
            library.write_show_assets(self.media_dir / sub["folder"], sub, meta.get("poster"),
                                      meta.get("fanart"), settings["write_nfo"])
        except OSError as e:
            log.warning("show assets failed: %s", e)

        entries = feed["entries"]
        if sub["kind"] == "playlist":
            entries = list(reversed(entries))  # treat the end of a playlist as "newest"
        known = {r["yt_id"] for r in self.db.all("SELECT yt_id FROM videos WHERE sub_id = ?", (sub_id,))}
        counts = {"wanted": 0, "skipped": 0, "ignored": 0}
        for idx, e in enumerate(entries):
            if e["yt_id"] in known:
                continue
            ok, why = passes_filters(sub, e)
            if not ok:
                status = "ignored"
            elif first and backfill != -1 and idx >= backfill:
                status = "skipped"
            else:
                status = "wanted"
            counts[status] += 1
            known.add(e["yt_id"])
            self.db.insert("videos", {
                "sub_id": sub_id, "yt_id": e["yt_id"], "title": e["title"], "url": e["url"],
                "duration": e.get("duration"), "upload_date": e.get("upload_date"),
                "thumbnail": e.get("thumbnail"), "status": status, "error": why or None,
                "discovered_at": now(),
            })
        # failed ones get a few more lives
        retried = self.db.execute(
            "UPDATE videos SET status='wanted' WHERE sub_id=? AND status='failed' AND attempts < ?",
            (sub_id, settings["max_attempts"]),
        ).rowcount
        if counts["wanted"] or first:
            bits = [f"{counts['wanted']} new"]
            if counts["skipped"]:
                bits.append(f"{counts['skipped']} older left on the shelf")
            if counts["ignored"]:
                bits.append(f"{counts['ignored']} filtered")
            self.db.log("info", "refresh", f"Checked {sub['name']}: " + ", ".join(bits), sub_id)
        return {"status": "ok", **counts, "retried": retried}

    # -- retention ----------------------------------------------------------
    def apply_retention(self) -> int:
        removed = 0
        subs = self.db.all("SELECT * FROM subscriptions WHERE retention_days > 0")
        for s in subs:
            cutoff = (datetime.now(timezone.utc) - timedelta(days=s["retention_days"])).strftime("%Y-%m-%dT%H:%M:%SZ")
            old = self.db.all(
                "SELECT * FROM videos WHERE sub_id=? AND status='done' AND downloaded_at < ?",
                (s["id"], cutoff),
            )
            for v in old:
                if v["file_path"]:
                    library.delete_media(v["file_path"])
                self.db.update("videos", v["id"], {"status": "deleted"})
                self.db.log("info", "deleted", f"Retention reaped: {v['title']}", s["id"], v["id"])
                removed += 1
        return removed

    # -- queue --------------------------------------------------------------
    async def _dispatcher(self) -> None:
        while True:
            try:
                limit = max(1, int(self.db.setting("concurrent_downloads") or 1))
                while len(self._active) < limit:
                    busy = ",".join(str(i) for i in self._active) or "0"
                    nxt = self.db.one(
                        f"SELECT v.id FROM videos v JOIN subscriptions s ON s.id = v.sub_id "
                        f"WHERE v.status='wanted' AND v.id NOT IN ({busy}) "
                        f"ORDER BY v.discovered_at, v.id LIMIT 1"
                    )
                    if not nxt:
                        break
                    vid = nxt["id"]
                    self.db.update("videos", vid, {"status": "downloading", "progress": 0})
                    self._active[vid] = asyncio.create_task(self._run(vid))
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("dispatcher failed")
            self._wake.clear()
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=5)
            except asyncio.TimeoutError:
                pass

    async def _run(self, video_id: int) -> None:
        try:
            await asyncio.to_thread(self.download_sync, video_id)
        finally:
            self._active.pop(video_id, None)
            self._cancel.discard(video_id)
            self.poke()

    def cancel(self, video_id: int) -> bool:
        if video_id in self._active:
            self._cancel.add(video_id)
            return True
        return False

    def active_ids(self) -> list[int]:
        return list(self._active)

    def download_sync(self, video_id: int) -> None:
        v = self.db.one("SELECT * FROM videos WHERE id = ?", (video_id,))
        if not v:
            return
        sub = self.db.one("SELECT * FROM subscriptions WHERE id = ?", (v["sub_id"],))
        if not sub:
            return
        profile = (self.db.one("SELECT * FROM profiles WHERE id = ?", (sub["profile_id"],))
                   if sub["profile_id"] else None) or self.db.one("SELECT * FROM profiles ORDER BY id LIMIT 1")
        settings = self.db.settings()
        self.db.update("videos", video_id, {
            "status": "downloading", "attempts": v["attempts"] + 1, "progress": 0, "error": None,
        })
        workdir = self.tmp_dir / f"dl-{video_id}"
        shutil.rmtree(workdir, ignore_errors=True)
        last = [0.0]

        def on_progress(p: dict) -> None:
            t = time.monotonic()
            if t - last[0] >= 1:
                last[0] = t
                self.db.update("videos", video_id, p)

        try:
            info = self.yt.download(
                v["url"], workdir, profile, progress=on_progress,
                should_cancel=lambda: video_id in self._cancel,
                rate_limit=settings["rate_limit"], thumbnails=settings["write_thumbnails"],
                cookies=self.cookies,
            )
            if video_id in self._cancel:
                raise ytdl_module.Cancelled()
            dest = library.finalize(workdir, info, self.media_dir / sub["folder"], sub["folder"],
                                    settings["naming_style"], settings["write_nfo"])
            self.db.update("videos", video_id, {
                "status": "done", "progress": 100, "speed": None, "eta": None,
                "file_path": str(dest), "file_size": dest.stat().st_size, "downloaded_at": now(),
                "title": info.get("title") or v["title"],
                "upload_date": info.get("upload_date") or v["upload_date"],
                "duration": info.get("duration") or v["duration"],
            })
            self.db.log("success", "downloaded", f"Hoarded: {info.get('title') or v['title']}", sub["id"], video_id)
        except Exception as e:  # noqa: BLE001
            if video_id in self._cancel or isinstance(e, ytdl_module.Cancelled):
                self.db.update("videos", video_id, {"status": "skipped", "progress": 0, "error": "Cancelled",
                                                    "speed": None, "eta": None})
                self.db.log("warning", "cancelled", f"Cancelled: {v['title']}", sub["id"], video_id)
            else:
                msg = str(e).replace("ERROR: ", "")[:500]
                self.db.update("videos", video_id, {"status": "failed", "error": msg, "speed": None, "eta": None})
                self.db.log("error", "failed", f"Failed: {v['title']}: {msg}", sub["id"], video_id)
        finally:
            shutil.rmtree(workdir, ignore_errors=True)
