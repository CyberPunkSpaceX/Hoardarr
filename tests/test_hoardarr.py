"""End-to-end-ish tests with a fake yt-dlp (YouTube isn't invited)."""
import asyncio
import http.server
import subprocess
import threading
import time
from functools import partial
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import library, ytdl
from app.db import DB
from app.engine import Engine
from app.main import create_app


class FakeYT:
    Cancelled = ytdl.Cancelled

    def __init__(self):
        self.entries = [
            {"yt_id": f"vid{i:03d}", "title": f"Episode {i}", "url": f"https://www.youtube.com/watch?v=vid{i:03d}",
             "duration": 600 if i % 4 else 30, "upload_date": f"202611{(i % 28) + 1:02d}", "thumbnail": None}
            for i in range(10, 0, -1)  # newest first
        ]
        self.fail_ids = set()
        self.downloads = []

    def fetch_feed(self, url, limit, cookies=None):
        if "broken" in url:
            raise RuntimeError("ERROR: This channel does not exist (much like my will to live)")
        ents = self.entries[:limit] if limit else self.entries
        return {"meta": {"title": "Test Channel", "playlist_title": "Test Channel - Videos", "remote_id": "UC123",
                         "description": "A channel", "poster": None, "fanart": None}, "entries": list(ents)}

    def download(self, url, workdir, profile, *, progress, should_cancel, rate_limit="", thumbnails=True, cookies=None):
        vid = url.split("v=")[1]
        if vid in self.fail_ids:
            raise RuntimeError("ERROR: Video unavailable")
        workdir.mkdir(parents=True, exist_ok=True)
        progress({"progress": 50.0, "speed": "1MiB/s", "eta": "00:01"})
        (workdir / f"{vid}.mkv").write_bytes(b"x" * 1000)
        (workdir / f"{vid}.jpg").write_bytes(b"jpg")
        (workdir / f"{vid}.en.srt").write_text("1\n00:00:00,000 --> 00:00:01,000\nhi\n")
        self.downloads.append(vid)
        e = next(x for x in self.entries if x["yt_id"] == vid)
        return {"id": vid, "title": e["title"] + ": a/b?", "upload_date": e["upload_date"],
                "duration": e["duration"], "description": "desc & <stuff>", "channel": "Test Channel"}


@pytest.fixture
def env(tmp_path):
    db = DB(tmp_path / "t.db")
    fake = FakeYT()
    eng = Engine(db, fake, media_dir=tmp_path / "media", tmp_dir=tmp_path / "tmp")
    return db, fake, eng, tmp_path


def add_sub(db, **kw):
    from app.db import now
    data = dict(name="Test Channel", url="https://www.youtube.com/@test/videos", kind="channel", folder="Test Channel",
                profile_id=1, check_interval=60, backfill=3, created_at=now())
    data.update(kw)
    return db.insert("subscriptions", data)


def test_normalize_url():
    assert ytdl.normalize_url("https://www.youtube.com/@LinusTechTips") == ("https://www.youtube.com/@LinusTechTips/videos", "channel")
    assert ytdl.normalize_url("https://youtube.com/@x/featured")[0] == "https://youtube.com/@x/videos"
    assert ytdl.normalize_url("https://www.youtube.com/@x/shorts") == ("https://www.youtube.com/@x/shorts", "channel")
    assert ytdl.normalize_url("https://www.youtube.com/channel/UCabc")[0].endswith("/channel/UCabc/videos")
    assert ytdl.normalize_url("https://www.youtube.com/watch?v=abc&list=PL123") == ("https://www.youtube.com/playlist?list=PL123", "playlist")


def test_format_for():
    assert ytdl.format_for({"audio_only": 1, "audio_format": "mp3"})["postprocessors"][0]["preferredcodec"] == "mp3"
    f = ytdl.format_for({"max_height": 720, "container": "mp4", "subtitles": 1, "subtitle_langs": "en, de", "sponsorblock": "sponsor"})
    assert "[height<=720]" in f["format"] and f["merge_output_format"] == "mp4"
    assert f["subtitleslangs"] == ["en", "de"]
    assert [p["key"] for p in f["postprocessors"]] == ["FFmpegSubtitlesConvertor", "SponsorBlock", "ModifyChapters"]
    assert ytdl._parse_rate("5M") == 5 * 1024 ** 2


def test_first_refresh_backfill_and_filters(env):
    db, fake, eng, _ = env
    sid = add_sub(db, min_duration=60)
    r = eng.refresh_sync(sid)
    assert r["status"] == "ok"
    rows = {v["yt_id"]: v["status"] for v in db.all("SELECT * FROM videos")}
    assert len(rows) == 10
    # newest first: vid010, vid009, vid008 are the 3 backfilled; vid008 is 30s -> ignored
    assert rows["vid010"] == "wanted" and rows["vid009"] == "wanted"
    assert rows["vid008"] == "ignored"
    assert rows["vid001"] == "skipped"
    # second refresh: only genuinely new things are wanted
    fake.entries.insert(0, {"yt_id": "vid999", "title": "Fresh", "url": "https://www.youtube.com/watch?v=vid999",
                            "duration": 900, "upload_date": "20261129", "thumbnail": None})
    r = eng.refresh_sync(sid)
    assert r["wanted"] == 1
    assert db.one("SELECT status FROM videos WHERE yt_id='vid999'")["status"] == "wanted"


def test_refresh_error_recorded(env):
    db, _, eng, _ = env
    sid = add_sub(db, url="https://www.youtube.com/@broken/videos")
    r = eng.refresh_sync(sid)
    assert r["status"] == "error"
    s = db.one("SELECT * FROM subscriptions WHERE id=?", (sid,))
    assert "does not exist" in s["last_error"] and s["last_checked"]


def test_download_and_library_layout(env):
    db, fake, eng, tmp = env
    sid = add_sub(db, backfill=0)
    eng.refresh_sync(sid)
    v = db.one("SELECT * FROM videos WHERE yt_id='vid010'")
    eng.download_sync(v["id"])
    v = db.one("SELECT * FROM videos WHERE id=?", (v["id"],))
    assert v["status"] == "done", v["error"]
    p = Path(v["file_path"])
    assert p.exists() and p.suffix == ".mkv"
    assert p.parent.name == "Season 2026"
    assert p.name == "Test Channel - S2026E111101 - Episode 10 ab [vid010].mkv"
    assert p.with_suffix(".jpg").exists() and p.with_suffix(".nfo").exists()
    assert (p.parent / (p.stem + ".en.srt")).exists()
    nfo = p.with_suffix(".nfo").read_text()
    assert "<season>2026</season>" in nfo and "<episode>111101</episode>" in nfo and "&amp; &lt;stuff&gt;" in nfo
    assert (tmp / "media" / "Test Channel" / "tvshow.nfo").exists()
    assert not (tmp / "tmp" / f"dl-{v['id']}").exists()
    # re-download keeps the same slot instead of making E111102
    eng.download_sync(v["id"])
    files = sorted(x.name for x in p.parent.iterdir())
    assert len([f for f in files if f.endswith(".mkv")]) == 1


def test_same_day_uploads_get_unique_episode_numbers(env, tmp_path):
    show = tmp_path / "show"
    info = {"id": "aaa", "title": "One", "upload_date": "20261129"}
    b1 = library.episode_base(show, "Show", info, "season_year")
    b1.parent.mkdir(parents=True)
    b1.with_suffix(".mkv").write_text("x")
    b2 = library.episode_base(show, "Show", {"id": "bbb", "title": "Two", "upload_date": "20261129"}, "season_year")
    assert "S2026E112901" in b1.name and "S2026E112902" in b2.name
    b3 = library.episode_base(show, "Show", {"id": "ccc", "title": "Three", "upload_date": "20261129"}, "date")
    assert b3.name == "Show - 2026-11-29 - Three [ccc]"


def test_failure_then_auto_retry(env):
    db, fake, eng, _ = env
    sid = add_sub(db, backfill=1)
    fake.fail_ids.add("vid010")
    eng.refresh_sync(sid)
    v = db.one("SELECT * FROM videos WHERE yt_id='vid010'")
    eng.download_sync(v["id"])
    v = db.one("SELECT * FROM videos WHERE id=?", (v["id"],))
    assert v["status"] == "failed" and "unavailable" in v["error"] and v["attempts"] == 1
    assert eng.refresh_sync(sid)["retried"] == 1
    assert db.one("SELECT status FROM videos WHERE id=?", (v["id"],))["status"] == "wanted"


def test_retention(env):
    db, fake, eng, _ = env
    sid = add_sub(db, backfill=1, retention_days=7)
    eng.refresh_sync(sid)
    v = db.one("SELECT * FROM videos WHERE yt_id='vid010'")
    eng.download_sync(v["id"])
    db.execute("UPDATE videos SET downloaded_at='2020-01-01T00:00:00Z' WHERE id=?", (v["id"],))
    path = Path(db.one("SELECT file_path FROM videos WHERE id=?", (v["id"],))["file_path"])
    assert eng.apply_retention() == 1
    assert not path.exists()
    assert db.one("SELECT status FROM videos WHERE id=?", (v["id"],))["status"] == "deleted"


def test_due_subscriptions(env):
    db, _, eng, _ = env
    a = add_sub(db)
    b = add_sub(db, url="https://x/2", last_checked="2999-01-01T00:00:00Z")
    c = add_sub(db, url="https://x/3", enabled=0)
    assert [s["id"] for s in eng.due_subscriptions()] == [a]


def test_api_flow(tmp_path, monkeypatch):
    monkeypatch.setattr("app.engine.config.MEDIA_DIR", tmp_path / "media")
    monkeypatch.setattr("app.engine.config.TMP_DIR", tmp_path / "tmp")
    fake = FakeYT()
    app = create_app(DB(tmp_path / "api.db"), yt=fake, start_engine=True)
    with TestClient(app) as c:
        assert c.get("/").status_code == 200 and "Hoardarr" in c.get("/").text
        assert c.get("/static/app.js").status_code == 200
        pv = c.post("/api/subscriptions/preview", json={"url": "https://www.youtube.com/@test"}).json()
        assert pv["name"] == "Test Channel" and pv["url"].endswith("/videos")
        assert c.post("/api/subscriptions/preview", json={"url": "https://www.youtube.com/@broken"}).status_code == 400
        s = c.post("/api/subscriptions", json={"url": "https://www.youtube.com/@test", "backfill": 2}).json()
        assert s["name"] == "Test Channel" and s["folder"] == "Test Channel"
        assert c.post("/api/subscriptions", json={"url": "https://www.youtube.com/@test/videos"}).status_code == 409
        # wait for the background refresh + downloads
        deadline = time.time() + 15
        while time.time() < deadline:
            done = [v for v in c.get(f"/api/subscriptions/{s['id']}/videos").json() if v["status"] == "done"]
            if len(done) == 2:
                break
            time.sleep(0.2)
        assert len(done) == 2, c.get("/api/history").json()
        vids = c.get(f"/api/subscriptions/{s['id']}/videos").json()
        skipped = [v for v in vids if v["status"] == "skipped"]
        assert c.post(f"/api/videos/{skipped[0]['id']}/download").json()["status"] == "wanted"
        assert c.post(f"/api/videos/{skipped[1]['id']}/ignore").json()["status"] == "ignored"
        assert c.get(f"/api/videos/{done[0]['id']}/thumb").status_code == 200
        st = c.get("/api/status").json()
        assert st["subscriptions"] == 1
        assert c.patch(f"/api/subscriptions/{s['id']}", json={"enabled": False}).json()["enabled"] == 0
        # profiles + settings
        p = c.post("/api/profiles", json={"name": "4K hoard", "max_height": 2160, "container": "mkv"}).json()
        assert c.put(f"/api/profiles/{p['id']}", json={"name": "4K", "max_height": 2160, "container": "webm"}).json()["container"] == "webm"
        assert c.delete(f"/api/profiles/{p['id']}").json()["ok"]
        assert c.delete("/api/profiles/1").status_code == 409  # in use
        assert c.put("/api/settings", json={"concurrent_downloads": 3}).json()["concurrent_downloads"] == 3
        assert c.put("/api/settings", json={"nope": 1}).status_code == 400
        h = c.get("/api/history").json()
        assert any(e["kind"] == "downloaded" for e in h)
        # delete with files
        r = c.delete(f"/api/subscriptions/{s['id']}?delete_files=true").json()
        assert r["files_deleted"] and not (tmp_path / "media" / "Test Channel").exists()
        assert c.get("/api/subscriptions").json() == []


def test_basic_auth(tmp_path, monkeypatch):
    monkeypatch.setattr("app.main.config.AUTH_PASSWORD", "hunter2")
    app = create_app(DB(tmp_path / "a.db"), yt=FakeYT(), start_engine=False)
    with TestClient(app) as c:
        assert c.get("/api/status").status_code == 401
        assert c.get("/api/health").status_code == 200
        assert c.get("/api/status", auth=("admin", "hunter2")).status_code == 200


def test_real_ytdlp_download_pipeline(tmp_path):
    """Real yt-dlp + ffmpeg against a local HTTP server, to prove the download/move/nfo plumbing."""
    src = tmp_path / "srv"
    src.mkdir()
    subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc=duration=2:size=320x240:rate=10",
                    "-f", "lavfi", "-i", "sine=duration=2", "-shortest", "-c:v", "libx264", "-c:a", "aac",
                    str(src / "clip.mp4")], check=True)
    handler = partial(http.server.SimpleHTTPRequestHandler, directory=str(src))
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        url = f"http://127.0.0.1:{srv.server_port}/clip.mp4"
        work = tmp_path / "work"
        seen = []
        info = ytdl.download(url, work, {"max_height": 1080, "container": "mp4"}, progress=seen.append,
                             should_cancel=lambda: False, thumbnails=False)
        info.setdefault("upload_date", "20261129")
        dest = library.finalize(work, info, tmp_path / "media" / "Local", "Local", "season_year")
        assert dest.exists() and dest.suffix == ".mp4" and dest.stat().st_size > 1000
        assert dest.with_suffix(".nfo").exists()
        # cancel path
        with pytest.raises(Exception):
            ytdl.download(url, tmp_path / "work2", {"container": "mp4"}, progress=lambda p: None,
                          should_cancel=lambda: True, thumbnails=False)
    finally:
        srv.shutdown()
