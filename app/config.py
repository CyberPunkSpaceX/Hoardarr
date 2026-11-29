"""Runtime configuration, read from environment variables.

Everything user-tunable at runtime lives in the settings table instead
(see db.DEFAULT_SETTINGS); this file only holds things you need before the
database exists.
"""
import os
from pathlib import Path

VERSION = "0.1.0"

CONFIG_DIR = Path(os.environ.get("HOARDARR_CONFIG", "/config"))
MEDIA_DIR = Path(os.environ.get("HOARDARR_MEDIA", "/media"))
DB_PATH = CONFIG_DIR / "hoardarr.db"
TMP_DIR = Path(os.environ.get("HOARDARR_TMP", str(CONFIG_DIR / "tmp")))
COOKIES_FILE = CONFIG_DIR / "cookies.txt"

# Optional HTTP basic auth for the web UI / API. Leave unset on a trusted LAN.
AUTH_USER = os.environ.get("HOARDARR_USER", "admin")
AUTH_PASSWORD = os.environ.get("HOARDARR_PASSWORD", "")

# Set to 0 to disable the background scheduler (used by tests).
SCHEDULER_ENABLED = os.environ.get("HOARDARR_SCHEDULER", "1") != "0"


def ensure_dirs() -> None:
    for d in (CONFIG_DIR, MEDIA_DIR, TMP_DIR):
        d.mkdir(parents=True, exist_ok=True)
