"""The only module that talks to yt-dlp. Keep it that way so tests can fake it."""
from __future__ import annotations

import re
from pathlib import Path
from typing import Callable

import yt_dlp

CHANNEL_RE = re.compile(
    r"^https?://(www\.|m\.)?youtube\.com/(@[^/?#]+|channel/[^/?#]+|c/[^/?#]+|user/[^/?#]+)/?(?P<tab>[^/?#]*)",
    re.I,
)
CHANNEL_TABS = {"videos", "shorts", "streams", "podcasts"}


class Cancelled(Exception):
    """Raised from the progress hook when the user hits cancel."""


def normalize_url(url: str) -> tuple[str, str]:
    """Return (url, kind). Bare channel URLs get pointed at their /videos tab,
    otherwise yt-dlp hands back a playlist-of-tabs, which is nobody's idea of fun."""
    url = url.strip()
    m = CHANNEL_RE.match(url)
    if m:
        tab = (m.group("tab") or "").lower()
        base = url.split("?")[0].rstrip("/")
        if tab not in CHANNEL_TABS:
            base = re.sub(r"/(featured|home|about|playlists|community)$", "", base, flags=re.I)
            base += "/videos"
        return base, "channel"
    if "list=" in url:
        list_id = re.search(r"list=([\w-]+)", url).group(1)
        return f"https://www.youtube.com/playlist?list={list_id}", "playlist"
    return url, "playlist"


def _base_opts(cookies: Path | None = None) -> dict:
    opts = {"quiet": True, "no_warnings": True, "noprogress": True, "ignoreerrors": False}
    if cookies and cookies.exists():
        opts["cookiefile"] = str(cookies)
    return opts


def _pick_thumbnail(thumbs: list[dict] | None, prefer: str) -> str | None:
    """prefer='square' for avatars (poster), 'wide' for banners (fanart)."""
    if not thumbs:
        return None
    scored = []
    for t in thumbs:
        w, h = t.get("width") or 0, t.get("height") or 0
        if not t.get("url"):
            continue
        ratio = (w / h) if h else 0
        tid = str(t.get("id", ""))
        if prefer == "square":
            ok = tid == "avatar_uncropped" or (h and 0.9 < ratio < 1.1)
        else:
            ok = tid == "banner_uncropped" or ratio > 2
        scored.append((ok, w * h, t["url"]))
    scored.sort(reverse=True)
    return scored[0][2] if scored and scored[0][0] else None


def fetch_feed(url: str, limit: int | None, cookies: Path | None = None) -> dict:
    """Flat-list a channel/playlist. Returns {'meta': {...}, 'entries': [...]} newest first."""
    opts = _base_opts(cookies) | {"extract_flat": "in_playlist", "lazy_playlist": True}
    if limit and limit > 0:
        opts["playlistend"] = limit
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=False)
    if not info:
        raise RuntimeError("yt-dlp returned nothing for that URL")
    thumbs = info.get("thumbnails")
    meta = {
        "title": info.get("channel") or info.get("uploader") or info.get("title") or "Unknown",
        "playlist_title": info.get("title"),
        "remote_id": info.get("channel_id") or info.get("id"),
        "description": info.get("description") or "",
        "poster": _pick_thumbnail(thumbs, "square"),
        "fanart": _pick_thumbnail(thumbs, "wide"),
    }
    entries = []
    for e in info.get("entries") or []:
        if not e or not e.get("id"):
            continue
        if e.get("_type") == "playlist":  # nested tab, skip
            continue
        if e.get("live_status") in ("is_upcoming", "is_live"):
            continue  # can't download the future. Yet.
        thumb = None
        if e.get("thumbnails"):
            thumb = e["thumbnails"][-1].get("url")
        entries.append({
            "yt_id": e["id"],
            "title": e.get("title") or e["id"],
            "url": e.get("url") if str(e.get("url", "")).startswith("http")
            else f"https://www.youtube.com/watch?v={e['id']}",
            "duration": int(e["duration"]) if e.get("duration") else None,
            "upload_date": e.get("upload_date"),
            "thumbnail": thumb,
        })
    return {"meta": meta, "entries": entries}


def format_for(profile: dict) -> dict:
    """Translate a quality profile row into yt-dlp options."""
    opts: dict = {}
    pps: list[dict] = []
    if profile.get("audio_only"):
        opts["format"] = "bestaudio/best"
        pps.append({"key": "FFmpegExtractAudio", "preferredcodec": profile.get("audio_format") or "m4a"})
    else:
        h = profile.get("max_height")
        container = profile.get("container") or "mp4"
        cap = f"[height<={h}]" if h else ""
        if container == "mp4":
            fmt = f"bv*{cap}[ext=mp4]+ba[ext=m4a]/bv*{cap}+ba/b{cap}/bv*+ba/b"
        else:
            fmt = f"bv*{cap}+ba/b{cap}/bv*+ba/b"
        opts["format"] = fmt
        opts["merge_output_format"] = container
    if profile.get("subtitles"):
        langs = [x.strip() for x in (profile.get("subtitle_langs") or "en").split(",") if x.strip()]
        opts |= {"writesubtitles": True, "writeautomaticsub": False, "subtitleslangs": langs}
        pps.append({"key": "FFmpegSubtitlesConvertor", "format": "srt", "when": "before_dl"})
    cats = [c.strip() for c in (profile.get("sponsorblock") or "").split(",") if c.strip()]
    if cats:
        pps.append({"key": "SponsorBlock", "categories": cats, "when": "after_filter"})
        pps.append({"key": "ModifyChapters", "remove_sponsor_segments": cats})
    opts["postprocessors"] = pps
    return opts


def download(url: str, workdir: Path, profile: dict, *, progress: Callable[[dict], None],
             should_cancel: Callable[[], bool], rate_limit: str = "",
             thumbnails: bool = True, cookies: Path | None = None) -> dict:
    """Download one video into workdir as <id>.<ext>. Returns the yt-dlp info dict."""
    workdir.mkdir(parents=True, exist_ok=True)

    def hook(d: dict) -> None:
        if should_cancel():
            raise Cancelled()
        if d.get("status") == "downloading":
            total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
            done = d.get("downloaded_bytes") or 0
            progress({
                "progress": round(done / total * 100, 1) if total else 0,
                "speed": (d.get("_speed_str") or "").strip(),
                "eta": (d.get("_eta_str") or "").strip(),
            })

    opts = _base_opts(cookies) | format_for(profile) | {
        "outtmpl": str(workdir / "%(id)s.%(ext)s"),
        "progress_hooks": [hook],
        "noplaylist": True,
        "writethumbnail": thumbnails,
        "retries": 5,
        "fragment_retries": 5,
    }
    if thumbnails:
        opts["postprocessors"] = [{"key": "FFmpegThumbnailsConvertor", "format": "jpg", "when": "before_dl"}] \
            + opts["postprocessors"]
    if rate_limit:
        opts["ratelimit"] = _parse_rate(rate_limit)
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=True)
        return ydl.sanitize_info(info)


def _parse_rate(s: str) -> int | None:
    m = re.fullmatch(r"\s*([\d.]+)\s*([KMG]?)i?B?\s*", s, re.I)
    if not m:
        return None
    mult = {"": 1, "K": 1024, "M": 1024**2, "G": 1024**3}[m.group(2).upper()]
    return int(float(m.group(1)) * mult)
