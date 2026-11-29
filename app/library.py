"""Turns a pile of <id>.<ext> files into something Plex/Jellyfin won't sneer at.

Layout (naming_style = season_year, the default):

    /media/<Channel>/
        tvshow.nfo  poster.jpg  fanart.jpg
        Season 2026/
            <Channel> - S2026E112901 - <Title> [<id>].mkv
            <Channel> - S2026E112901 - <Title> [<id>].nfo
            <Channel> - S2026E112901 - <Title> [<id>].jpg
            <Channel> - S2026E112901 - <Title> [<id>].en.srt

Season = upload year, episode = MMDD + a two digit counter for days when the
creator uploads more than once. naming_style = date swaps the SxxEyy bit for
the upload date, which Plex's date-based TV matching understands.
"""
from __future__ import annotations

import re
import shutil
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from xml.sax.saxutils import escape

VIDEO_EXTS = {".mp4", ".mkv", ".webm", ".m4a", ".mp3", ".opus", ".ogg", ".flac", ".wav", ".aac", ".mov"}
_BAD = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def sanitize(name: str, max_len: int = 120) -> str:
    name = _BAD.sub("", name or "").strip().strip(".")
    name = re.sub(r"\s+", " ", name)
    if len(name) > max_len:
        name = name[:max_len].rstrip()
    return name or "Untitled"


def upload_date(info: dict) -> datetime:
    d = info.get("upload_date")
    if d and re.fullmatch(r"\d{8}", str(d)):
        return datetime.strptime(str(d), "%Y%m%d")
    if info.get("timestamp"):
        return datetime.fromtimestamp(info["timestamp"], timezone.utc).replace(tzinfo=None)
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _find_existing(season_dir: Path, yt_id: str) -> Path | None:
    if not season_dir.exists():
        return None
    tag = f"[{yt_id}]"
    for p in season_dir.iterdir():
        if tag in p.name and p.suffix.lower() in VIDEO_EXTS:
            return p
    return None


def episode_base(show_dir: Path, show: str, info: dict, style: str) -> Path:
    """Return the destination path without extension."""
    dt = upload_date(info)
    season_dir = show_dir / f"Season {dt.year}"
    yt_id = info["id"]
    title = sanitize(info.get("title") or yt_id)
    existing = _find_existing(season_dir, yt_id)
    if existing:  # re-download: keep the same slot
        return existing.with_suffix("")
    if style == "date":
        return season_dir / f"{show} - {dt:%Y-%m-%d} - {title} [{yt_id}]"
    prefix = f"S{dt.year}E{dt:%m%d}"
    taken = set()
    if season_dir.exists():
        for p in season_dir.iterdir():
            m = re.search(rf"{prefix}(\d\d)", p.name)
            if m:
                taken.add(int(m.group(1)))
    n = 1
    while n in taken:
        n += 1
    return season_dir / f"{show} - {prefix}{n:02d} - {title} [{yt_id}]"


def episode_numbers(base: Path) -> tuple[int | None, int | None]:
    m = re.search(r"S(\d{4})E(\d{6})", base.name)
    return (int(m.group(1)), int(m.group(2))) if m else (None, None)


def finalize(workdir: Path, info: dict, show_dir: Path, show: str, style: str,
             write_nfo: bool = True) -> Path:
    """Move the downloaded files out of workdir into the library. Returns the media path."""
    yt_id = info["id"]
    files = sorted(workdir.glob(f"{yt_id}*"))
    media = [f for f in files if f.suffix.lower() in VIDEO_EXTS]
    if not media:
        raise RuntimeError("download finished but no media file showed up (spooky)")
    media.sort(key=lambda f: f.stat().st_size, reverse=True)
    main = media[0]
    base = episode_base(show_dir, show, info, style)
    base.parent.mkdir(parents=True, exist_ok=True)

    # wipe stale siblings from an earlier download of the same video
    for old in base.parent.glob(f"{glob_escape(base.name)}*"):
        old.unlink()

    dest = base.with_name(base.name + main.suffix.lower())
    shutil.move(str(main), dest)
    for f in files:
        if f == main or not f.exists():
            continue
        rest = f.name[len(yt_id):]          # e.g. ".jpg", ".en.srt"
        if f.suffix.lower() in (".jpg", ".png", ".webp"):
            rest = ".jpg" if f.suffix.lower() == ".jpg" else f.suffix.lower()
        elif f.suffix.lower() not in (".srt", ".vtt", ".ass"):
            continue
        shutil.move(str(f), base.with_name(base.name + rest))
    if write_nfo:
        write_episode_nfo(base.with_name(base.name + ".nfo"), info, show, base)
    return dest


def glob_escape(s: str) -> str:
    return re.sub(r"([\[\]*?])", r"[\1]", s)


def write_episode_nfo(path: Path, info: dict, show: str, base: Path) -> None:
    season, episode = episode_numbers(base)
    dt = upload_date(info)
    runtime = round((info.get("duration") or 0) / 60)
    parts = [
        "<?xml version=\"1.0\" encoding=\"UTF-8\" standalone=\"yes\"?>",
        "<episodedetails>",
        f"  <title>{escape(info.get('title') or info['id'])}</title>",
        f"  <showtitle>{escape(show)}</showtitle>",
        f"  <season>{season or dt.year}</season>",
    ]
    if episode:
        parts.append(f"  <episode>{episode}</episode>")
    parts += [
        f"  <aired>{dt:%Y-%m-%d}</aired>",
        f"  <premiered>{dt:%Y-%m-%d}</premiered>",
        f"  <plot>{escape(info.get('description') or '')}</plot>",
        f"  <runtime>{runtime}</runtime>",
        f"  <studio>{escape(info.get('channel') or info.get('uploader') or show)}</studio>",
        f"  <uniqueid type=\"youtube\" default=\"true\">{escape(info['id'])}</uniqueid>",
        "</episodedetails>",
        "",
    ]
    path.write_text("\n".join(parts), encoding="utf-8")


def write_show_assets(show_dir: Path, sub: dict, poster: str | None, fanart: str | None,
                      write_nfo: bool = True) -> None:
    show_dir.mkdir(parents=True, exist_ok=True)
    if write_nfo:
        nfo = show_dir / "tvshow.nfo"
        nfo.write_text(
            "<?xml version=\"1.0\" encoding=\"UTF-8\" standalone=\"yes\"?>\n<tvshow>\n"
            f"  <title>{escape(sub['name'])}</title>\n"
            f"  <plot>{escape(sub.get('description') or '')}</plot>\n"
            f"  <studio>YouTube</studio>\n"
            f"  <uniqueid type=\"youtube\" default=\"true\">{escape(sub.get('remote_id') or '')}</uniqueid>\n"
            "</tvshow>\n",
            encoding="utf-8",
        )
    for url, name in ((poster, "poster.jpg"), (fanart, "fanart.jpg")):
        target = show_dir / name
        if url and not target.exists():
            try:
                fetch_image(url, target)
            except Exception:
                pass  # a missing poster is sad but not fatal


def fetch_image(url: str, target: Path) -> None:
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 Hoardarr"})
    with urllib.request.urlopen(req, timeout=20) as r, open(target, "wb") as f:
        shutil.copyfileobj(r, f)


def delete_media(media_path: str | Path) -> int:
    """Delete a media file plus its sidecars. Returns number of files removed."""
    p = Path(media_path)
    base = p.with_suffix("")
    n = 0
    if not base.parent.exists():
        return 0
    for f in base.parent.glob(f"{glob_escape(base.name)}*"):
        f.unlink()
        n += 1
    # tidy empty season folder
    try:
        base.parent.rmdir()
    except OSError:
        pass
    return n
