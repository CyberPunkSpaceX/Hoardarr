"""HTTP API + static UI."""
from __future__ import annotations

import asyncio
import base64
import logging
import secrets
import shutil
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Optional

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import config, library
from . import ytdl as ytdl_module
from .db import DB, now
from .engine import Engine

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
STATIC = Path(__file__).parent / "static"


def _ytdlp_version() -> str | None:
    try:
        from yt_dlp.version import __version__
        return __version__
    except Exception:
        return None


# -- request models ---------------------------------------------------------
class SubIn(BaseModel):
    url: str
    name: Optional[str] = None
    folder: Optional[str] = None
    profile_id: Optional[int] = None
    enabled: bool = True
    check_interval: Optional[int] = None
    backfill: int = 5
    title_include: str = ""
    title_exclude: str = ""
    min_duration: int = 0
    max_duration: int = 0
    retention_days: int = 0

class SubPatch(BaseModel):
    name: Optional[str] = None
    folder: Optional[str] = None
    profile_id: Optional[int] = None
    enabled: Optional[bool] = None
    check_interval: Optional[int] = Field(None, ge=5)
    title_include: Optional[str] = None
    title_exclude: Optional[str] = None
    min_duration: Optional[int] = None
    max_duration: Optional[int] = None
    retention_days: Optional[int] = None

class ProfileIn(BaseModel):
    name: str
    max_height: Optional[int] = None
    container: str = "mp4"
    audio_only: bool = False
    audio_format: str = "m4a"
    subtitles: bool = False
    subtitle_langs: str = "en"
    sponsorblock: str = ""

class UrlIn(BaseModel):
    url: str


def create_app(db: DB | None = None, yt=ytdl_module, start_engine: bool | None = None) -> FastAPI:
    if db is None:
        config.ensure_dirs()
        db = DB(config.DB_PATH)
    engine = Engine(db, yt)
    run_engine = config.SCHEDULER_ENABLED if start_engine is None else start_engine

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if run_engine:
            await engine.start()
        yield
        if run_engine:
            await engine.stop()

    app = FastAPI(title="Hoardarr", version=config.VERSION, lifespan=lifespan)
    app.state.db = db
    app.state.engine = engine

    # -- optional basic auth --------------------------------------------------
    @app.middleware("http")
    async def auth(request: Request, call_next):
        if config.AUTH_PASSWORD and request.url.path != "/api/health":
            ok = False
            h = request.headers.get("authorization", "")
            if h.lower().startswith("basic "):
                try:
                    user, _, pw = base64.b64decode(h[6:]).decode().partition(":")
                    ok = secrets.compare_digest(user, config.AUTH_USER) and \
                        secrets.compare_digest(pw, config.AUTH_PASSWORD)
                except Exception:
                    ok = False
            if not ok:
                return Response("Who goes there?", 401, {"WWW-Authenticate": 'Basic realm="Hoardarr"'})
        return await call_next(request)

    def sub_or_404(sub_id: int) -> dict:
        s = db.one("SELECT * FROM subscriptions WHERE id = ?", (sub_id,))
        if not s:
            raise HTTPException(404, "No such subscription. It may have been sent to a farm upstate.")
        return s

    def video_or_404(vid: int) -> dict:
        v = db.one("SELECT * FROM videos WHERE id = ?", (vid,))
        if not v:
            raise HTTPException(404, "No such video")
        return v

    def decorate(s: dict) -> dict:
        stats = db.one(
            "SELECT COUNT(*) total, "
            "SUM(status='done') done, SUM(status IN ('wanted','downloading')) queued, "
            "SUM(status='failed') failed, SUM(status='skipped') skipped, "
            "COALESCE(SUM(CASE WHEN status='done' THEN file_size END),0) bytes "
            "FROM videos WHERE sub_id = ?", (s["id"],))
        return s | {"stats": {k: v or 0 for k, v in stats.items()},
                    "refreshing": engine.is_refreshing(s["id"])}

    # -- system ---------------------------------------------------------------
    @app.get("/api/health")
    def health():
        return {"ok": True}

    @app.get("/api/status")
    def status():
        counts = {r["status"]: r["n"] for r in db.all("SELECT status, COUNT(*) n FROM videos GROUP BY status")}
        try:
            du = shutil.disk_usage(engine.media_dir)
            disk = {"total": du.total, "free": du.free}
        except OSError:
            disk = None
        return {
            "version": config.VERSION,
            "yt_dlp": _ytdlp_version(),
            "subscriptions": db.one("SELECT COUNT(*) n FROM subscriptions")["n"],
            "videos": counts,
            "active": engine.active_ids(),
            "disk": disk,
            "media_dir": str(engine.media_dir),
            "cookies_present": config.COOKIES_FILE.exists(),
        }

    # -- subscriptions ----------------------------------------------------------
    @app.get("/api/subscriptions")
    def list_subs():
        return [decorate(s) for s in db.all("SELECT * FROM subscriptions ORDER BY name COLLATE NOCASE")]

    @app.post("/api/subscriptions/preview")
    async def preview(body: UrlIn):
        url, kind = ytdl_module.normalize_url(body.url)
        try:
            feed = await asyncio.to_thread(yt.fetch_feed, url, 6, engine.cookies)
        except Exception as e:  # noqa: BLE001
            raise HTTPException(400, f"yt-dlp couldn't make sense of that: {str(e).replace('ERROR: ', '')[:300]}")
        meta = feed["meta"]
        name = meta["title"] if kind == "channel" else (meta.get("playlist_title") or meta["title"])
        return {"url": url, "kind": kind, "name": name, "poster": meta.get("poster"),
                "description": meta.get("description"), "entries": feed["entries"][:6]}

    @app.post("/api/subscriptions", status_code=201)
    async def add_sub(body: SubIn):
        url, kind = ytdl_module.normalize_url(body.url)
        if db.one("SELECT id FROM subscriptions WHERE url = ?", (url,)):
            raise HTTPException(409, "You're already hoarding that one.")
        name = body.name
        if not name:
            try:
                feed = await asyncio.to_thread(yt.fetch_feed, url, 1, engine.cookies)
                m = feed["meta"]
                name = m["title"] if kind == "channel" else (m.get("playlist_title") or m["title"])
            except Exception as e:  # noqa: BLE001
                raise HTTPException(400, f"yt-dlp couldn't make sense of that: {str(e)[:300]}")
        folder = library.sanitize(body.folder or name)
        profile_id = body.profile_id or db.one("SELECT id FROM profiles ORDER BY id LIMIT 1")["id"]
        sid = db.insert("subscriptions", {
            "name": name, "url": url, "kind": kind, "folder": folder, "profile_id": profile_id,
            "enabled": int(body.enabled),
            "check_interval": body.check_interval or db.setting("default_check_interval"),
            "backfill": body.backfill, "title_include": body.title_include,
            "title_exclude": body.title_exclude, "min_duration": body.min_duration,
            "max_duration": body.max_duration, "retention_days": body.retention_days,
            "created_at": now(),
        })
        db.log("info", "subscribed", f"Subscribed to {name}", sid)
        asyncio.create_task(engine.refresh(sid))
        return decorate(sub_or_404(sid))

    @app.get("/api/subscriptions/{sub_id}")
    def get_sub(sub_id: int):
        return decorate(sub_or_404(sub_id))

    @app.patch("/api/subscriptions/{sub_id}")
    def patch_sub(sub_id: int, body: SubPatch):
        sub_or_404(sub_id)
        data = body.model_dump(exclude_none=True)
        if "enabled" in data:
            data["enabled"] = int(data["enabled"])
        if "folder" in data:
            data["folder"] = library.sanitize(data["folder"])
        db.update("subscriptions", sub_id, data)
        return decorate(sub_or_404(sub_id))

    @app.delete("/api/subscriptions/{sub_id}")
    def delete_sub(sub_id: int, delete_files: bool = False):
        s = sub_or_404(sub_id)
        for v in db.all("SELECT id FROM videos WHERE sub_id = ? AND status='downloading'", (sub_id,)):
            engine.cancel(v["id"])
        db.execute("DELETE FROM subscriptions WHERE id = ?", (sub_id,))
        removed = False
        if delete_files and s["folder"]:
            target = (engine.media_dir / s["folder"]).resolve()
            if target != engine.media_dir.resolve() and engine.media_dir.resolve() in target.parents:
                shutil.rmtree(target, ignore_errors=True)
                removed = True
        db.log("warning", "unsubscribed",
               f"Unsubscribed from {s['name']}" + (" and burned the files" if removed else ""))
        return {"ok": True, "files_deleted": removed}

    @app.post("/api/subscriptions/{sub_id}/refresh")
    async def refresh_sub(sub_id: int):
        sub_or_404(sub_id)
        return await engine.refresh(sub_id)

    @app.post("/api/subscriptions/refresh-all")
    async def refresh_all():
        async def go():
            for s in db.all("SELECT id FROM subscriptions WHERE enabled = 1"):
                await engine.refresh(s["id"])
        asyncio.create_task(go())
        return {"ok": True}

    @app.get("/api/subscriptions/{sub_id}/videos")
    def sub_videos(sub_id: int, status: Optional[str] = None):
        sub_or_404(sub_id)
        q, p = "SELECT * FROM videos WHERE sub_id = ?", [sub_id]
        if status:
            q += " AND status = ?"
            p.append(status)
        q += " ORDER BY COALESCE(upload_date, '') DESC, discovered_at DESC, id DESC"
        return db.all(q, p)

    @app.post("/api/subscriptions/{sub_id}/grab-all")
    def grab_all(sub_id: int):
        sub_or_404(sub_id)
        n = db.execute("UPDATE videos SET status='wanted', error=NULL WHERE sub_id=? AND status IN ('skipped','failed')",
                       (sub_id,)).rowcount
        engine.poke()
        return {"queued": n}

    # -- videos -------------------------------------------------------------
    @app.post("/api/videos/{vid}/download")
    def grab(vid: int):
        v = video_or_404(vid)
        if v["status"] == "downloading":
            return v
        db.update("videos", vid, {"status": "wanted", "error": None, "attempts": 0})
        engine.poke()
        return video_or_404(vid)

    @app.post("/api/videos/{vid}/ignore")
    def ignore(vid: int):
        v = video_or_404(vid)
        if v["status"] == "downloading":
            engine.cancel(vid)
        db.update("videos", vid, {"status": "ignored", "error": "Ignored by you"})
        return video_or_404(vid)

    @app.post("/api/videos/{vid}/cancel")
    def cancel(vid: int):
        v = video_or_404(vid)
        if v["status"] == "wanted":
            db.update("videos", vid, {"status": "skipped", "error": "Removed from queue"})
        elif not engine.cancel(vid):
            raise HTTPException(409, "Not in the queue")
        return {"ok": True}

    @app.delete("/api/videos/{vid}/file")
    def delete_file(vid: int):
        v = video_or_404(vid)
        n = library.delete_media(v["file_path"]) if v["file_path"] else 0
        db.update("videos", vid, {"status": "deleted", "file_path": None})
        db.log("warning", "deleted", f"Deleted from disk: {v['title']}", v["sub_id"], vid)
        return {"removed": n}

    @app.get("/api/videos/{vid}/thumb")
    def thumb(vid: int):
        v = video_or_404(vid)
        if v["file_path"]:
            p = Path(v["file_path"]).with_suffix(".jpg")
            if p.exists():
                return FileResponse(p)
        raise HTTPException(404)

    # -- activity -----------------------------------------------------------
    @app.get("/api/queue")
    def queue():
        return db.all(
            "SELECT v.*, s.name sub_name FROM videos v JOIN subscriptions s ON s.id = v.sub_id "
            "WHERE v.status IN ('wanted','downloading') "
            "ORDER BY v.status = 'downloading' DESC, v.discovered_at, v.id")

    @app.get("/api/failed")
    def failed():
        return db.all(
            "SELECT v.*, s.name sub_name FROM videos v JOIN subscriptions s ON s.id = v.sub_id "
            "WHERE v.status = 'failed' ORDER BY v.discovered_at DESC LIMIT 200")

    @app.post("/api/failed/retry")
    def retry_failed():
        n = db.execute("UPDATE videos SET status='wanted', error=NULL, attempts=0 WHERE status='failed'").rowcount
        engine.poke()
        return {"queued": n}

    @app.get("/api/history")
    def history(limit: int = 100, offset: int = 0, level: Optional[str] = None):
        q, p = "SELECT e.*, s.name sub_name FROM events e LEFT JOIN subscriptions s ON s.id = e.sub_id", []
        if level:
            q += " WHERE e.level = ?"
            p.append(level)
        q += " ORDER BY e.id DESC LIMIT ? OFFSET ?"
        p += [min(limit, 500), offset]
        return db.all(q, p)

    @app.delete("/api/history")
    def clear_history():
        db.execute("DELETE FROM events")
        return {"ok": True}

    # -- profiles -----------------------------------------------------------
    @app.get("/api/profiles")
    def profiles():
        return db.all("SELECT * FROM profiles ORDER BY id")

    def _profile_data(body: ProfileIn) -> dict:
        d = body.model_dump()
        d["audio_only"] = int(d["audio_only"])
        d["subtitles"] = int(d["subtitles"])
        if d["container"] not in ("mp4", "mkv", "webm"):
            raise HTTPException(400, "container must be mp4, mkv or webm")
        return d

    @app.post("/api/profiles", status_code=201)
    def add_profile(body: ProfileIn):
        try:
            pid = db.insert("profiles", _profile_data(body))
        except Exception:
            raise HTTPException(409, "A profile with that name already exists")
        return db.one("SELECT * FROM profiles WHERE id = ?", (pid,))

    @app.put("/api/profiles/{pid}")
    def put_profile(pid: int, body: ProfileIn):
        if not db.one("SELECT id FROM profiles WHERE id = ?", (pid,)):
            raise HTTPException(404)
        db.update("profiles", pid, _profile_data(body))
        return db.one("SELECT * FROM profiles WHERE id = ?", (pid,))

    @app.delete("/api/profiles/{pid}")
    def delete_profile(pid: int):
        if db.one("SELECT COUNT(*) n FROM profiles")["n"] <= 1:
            raise HTTPException(409, "Can't delete the last profile. Something has to survive.")
        if db.one("SELECT id FROM subscriptions WHERE profile_id = ? LIMIT 1", (pid,)):
            raise HTTPException(409, "Profile is in use by a subscription")
        db.execute("DELETE FROM profiles WHERE id = ?", (pid,))
        return {"ok": True}

    # -- settings -----------------------------------------------------------
    @app.get("/api/settings")
    def get_settings():
        return db.settings()

    @app.put("/api/settings")
    def put_settings(body: dict):
        try:
            db.set_settings(body)
        except KeyError as e:
            raise HTTPException(400, f"Unknown setting {e}")
        engine.poke()
        return db.settings()

    # -- UI -----------------------------------------------------------------
    app.mount("/static", StaticFiles(directory=STATIC), name="static")

    @app.get("/{path:path}", include_in_schema=False)
    def spa(path: str):
        if path.startswith("api/"):
            return JSONResponse({"detail": "Not found"}, 404)
        return FileResponse(STATIC / "index.html")

    return app


