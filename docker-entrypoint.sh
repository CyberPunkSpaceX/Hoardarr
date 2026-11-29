#!/bin/sh
set -e
# YouTube changes things constantly; a stale yt-dlp is a dead yt-dlp.
if [ "${YTDLP_AUTO_UPDATE:-true}" = "true" ]; then
  echo "Updating yt-dlp..."
  pip install --no-cache-dir -q -U "yt-dlp[default]" || echo "yt-dlp update failed, carrying on with what we've got"
fi
mkdir -p "$HOARDARR_CONFIG" "$HOARDARR_MEDIA"
if [ "$(id -u)" = "0" ]; then
  groupadd -o -g "$PGID" hoardarr 2>/dev/null || true
  useradd -o -u "$PUID" -g "$PGID" -M -d /config hoardarr 2>/dev/null || true
  chown "$PUID:$PGID" "$HOARDARR_CONFIG" || true
  exec gosu "$PUID:$PGID" "$@"
fi
exec "$@"
