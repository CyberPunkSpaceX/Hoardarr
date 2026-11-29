# 💀 Hoardarr

**Sonarr, but for YouTube.** Subscribe to channels and playlists, and Hoardarr checks them on a
schedule, downloads new uploads with [yt-dlp](https://github.com/yt-dlp/yt-dlp), and files them
into a Plex / Jellyfin / Emby / Kodi friendly library with metadata and thumbnails. Because
videos get deleted, channels get nuked, and the internet is not forever. Your hard drive is
(until it isn't).

> For personal archiving of content you have the right to download. Hoardarr does not and will
> not circumvent DRM. It also won't help you with your hoarding problem. It *is* the problem.

## Features

- **Subscriptions** for channels (Videos, Shorts or Streams tab) and playlists, with a lookup
  preview before you commit
- **Scheduled checks** per subscription (default hourly) plus "check now"
- **Backfill control** on first check: nothing old, latest N, or everything
- **Download queue** with live progress, speed, ETA, cancel, and configurable concurrency
- **Auto-retry** of failed downloads, plus one-click retry
- **Quality profiles**: max resolution, mp4/mkv/webm, audio-only (m4a/mp3/opus/flac),
  subtitles as `.srt` sidecars, and **SponsorBlock** segment removal
- **Filters**: title include/exclude regex, min/max duration (goodbye, 30 second "content")
- **Retention**: auto-delete downloads after N days, per subscription
- **Library layout** that media servers understand, with `tvshow.nfo`, `poster.jpg`, `fanart.jpg`,
  per-episode `.nfo` and thumbnail
- **History** of everything that happened, and a web UI that works on your phone
- Optional **basic auth**, optional **cookies.txt** for members-only / age-gated videos you can
  already watch

## Quick start (Docker Compose)

```bash
git clone <this repo> hoardarr && cd hoardarr
# edit docker-compose.yml: point /media at your YouTube library folder, set PUID/PGID/TZ
docker compose up -d --build
```

Open `http://<your-server>:8686`, hit **Add subscription**, paste a channel URL, done.

Then add the media folder to Plex or Jellyfin as a **TV Shows** library:

- **Jellyfin / Emby / Kodi**: enable the NFO metadata reader for the library. Titles, air dates,
  descriptions and artwork come from the `.nfo` files and images Hoardarr writes.
- **Plex**: use the "Personal Media Shows" agent (or "Plex Series" with local media assets enabled).
  If Plex keeps trying to match channels to real TV shows, switch naming to the date style in
  Settings.

## Library layout

```
/media/
  Some Channel/
    tvshow.nfo  poster.jpg  fanart.jpg
    Season 2026/
      Some Channel - S2026E112901 - Video Title [dQw4w9WgXcQ].mkv
      Some Channel - S2026E112901 - Video Title [dQw4w9WgXcQ].nfo
      Some Channel - S2026E112901 - Video Title [dQw4w9WgXcQ].jpg
      Some Channel - S2026E112901 - Video Title [dQw4w9WgXcQ].en.srt
```

Season = upload year. Episode = `MMDD` + a two digit counter, so three uploads on the same day
become `E112901`, `E112902`, `E112903`. The YouTube ID in brackets lets Hoardarr find a video
again if you re-download it.

## Configuration

Environment variables (see `docker-compose.yml`):

| Variable | Default | What it does |
|---|---|---|
| `PUID` / `PGID` | `1000` | User/group that owns the files it writes |
| `HOARDARR_PASSWORD` | *(unset)* | Turns on HTTP basic auth (user `admin`, or `HOARDARR_USER`) |
| `YTDLP_AUTO_UPDATE` | `true` | Upgrades yt-dlp on every container start. YouTube breaks things often, so leave this on |
| `HOARDARR_CONFIG` | `/config` | Database, temp downloads, `cookies.txt` |
| `HOARDARR_MEDIA` | `/media` | Library root |

Everything else (concurrency, bandwidth limit, naming style, NFO/thumbnail toggles, scan sizes,
retry attempts) lives in **Settings** in the UI.

### Cookies

For members-only or age-restricted videos your account can already watch, export a Netscape
format `cookies.txt` from your browser, drop it in the config folder, and tick "Use cookies.txt" in
Settings. Use a throwaway account if you're attached to yours; YouTube is not always kind to
accounts that download a lot.

## Running without Docker

Needs Python 3.11+ and ffmpeg.

```bash
python -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
HOARDARR_CONFIG=./config HOARDARR_MEDIA=./media \
  uvicorn app.main:create_app --factory --host 0.0.0.0 --port 8686
```

## Development

```bash
pip install -r requirements.txt pytest httpx
pytest -q
```

The tests use a fake yt-dlp for the subscription / queue / API logic, and real yt-dlp + ffmpeg
against a local HTTP server for the download and library plumbing, so they run offline.

Code map:

| File | What lives there |
|---|---|
| `app/ytdl.py` | The only module that touches yt-dlp: feed listing, format selection, downloads |
| `app/engine.py` | Scheduler, discovery (backfill, filters), download queue, retries, retention |
| `app/library.py` | File naming, moving into the library, NFO and artwork |
| `app/db.py` | SQLite schema, settings, event log |
| `app/main.py` | FastAPI routes and static UI |
| `app/static/` | The web UI (vanilla JS, no build step) |

## Similar projects

If Hoardarr isn't your flavour of hoarding: [Tube Archivist](https://github.com/tubearchivist/tubearchivist)
(full self-hosted YouTube clone with its own player and search), [Pinchflat](https://github.com/kieraneglin/pinchflat)
(very close in spirit, Elixir), and [ytdl-sub](https://github.com/jmbannon/ytdl-sub) (config-file driven,
no UI, extremely flexible).
