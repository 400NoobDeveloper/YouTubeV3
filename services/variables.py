"""
config.py — Env vars load karta hai.
"""

import os

from dotenv import load_dotenv

load_dotenv()


def _get_int(name: str, default: int = 0) -> int:
    val = os.environ.get(name)
    if not val:
        return default
    try:
        return int(val)
    except ValueError:
        return default


def _get_bool(name: str, default: bool = False) -> bool:
    """1 / true / yes / on  ->  True,  0 / false / no / off  ->  False,  unset / empty -> default."""
    val = os.environ.get(name)
    if val is None or not val.strip():
        return default
    return val.strip().lower() in ("1", "true", "yes", "on", "y")


def _get_int_list(name: str) -> list[int]:
    val = os.environ.get(name, "")
    out = []
    for part in val.split(","):
        part = part.strip()
        if part.isdigit():
            out.append(int(part))
    return out


# ── Telegram credentials ──────────────────────────────────────────────
API_ID = _get_int("API_ID")
API_HASH = os.environ.get("API_HASH", "")
BOT_TOKEN = os.environ.get("BOT_TOKEN", "")

# ── Database ──────────────────────────────────────────────────────────
MONGO_URI = os.environ.get("MONGO_URI", "")
DB_NAME = os.environ.get("DB_NAME", "yt_downloader_bot")

# ── Admins ─────────────────────────────────────────────────────────────
ADMIN_IDS = _get_int_list("ADMIN_IDS")

# ── Behaviour / limits ─────────────────────────────────────────────────
# Playlist downloads only: a playlist item bigger than this is skipped (counted as failed).
# Single videos are NOT limited by it any more - a file above SPLIT_SIZE_MB is split into parts.
MAX_FILE_SIZE_MB = _get_int("MAX_FILE_SIZE_MB", 2000)
MAX_CONCURRENT_DOWNLOADS = _get_int("MAX_CONCURRENT_DOWNLOADS", 3)
MAX_PLAYLIST_ITEMS = _get_int("MAX_PLAYLIST_ITEMS", 15)

# ── Big files: split instead of reject ─────────────────────────────────
# A file bigger than this (in MiB) is cut into parts of at most this size and the parts are sent
# one after the other ("Part 1/N", "Part 2/N" ...). Telegram's hard limit is 2000 MiB per file
# (4000 MiB for a Premium account), so the default keeps a ~50 MiB safety margin below it.
# Premium account (4 GB uploads): set 3900. On a normal account / bot the value is capped
# automatically at (2000 - 50) MiB, whatever you set here.
SPLIT_SIZE_MB = max(100, _get_int("SPLIT_SIZE_MB", 1950))

# Set at start-up by bot.py from the logged-in account (do not set it yourself).
ACCOUNT_IS_PREMIUM = False

# ── Quality: no re-encoding by default ─────────────────────────────────
# Everything is merged with ffmpeg stream copy (-c copy, +faststart): no quality loss, almost no
# CPU. Set REENCODE_H264=1 to bring the old behaviour back (VP9 / AV1 streams converted to H.264
# with libx264 crf 20 for older phones) - it is slow, CPU hungry and lossy, so it is OFF by default.
REENCODE_H264 = _get_bool("REENCODE_H264", False)

# Only used when REENCODE_H264=1. Videos whose stream is not H.264 (VP9/AV1) are converted up to
# this height; above it (1440p / 4K) they are just merged. 0 = never convert, 99999 = always.
REENCODE_MAX_HEIGHT = _get_int("REENCODE_MAX_HEIGHT", 1080)
DOWNLOAD_DIR = os.environ.get("DOWNLOAD_DIR", "downloads")
COOKIES_FILE = os.environ.get("COOKIES_FILE", "cookies.txt")

# ── Download speed / stability (all optional, the defaults are safe) ───
# YouTube streams are fetched as 10 MB ranged fragments over this many parallel connections
# (yt-dlp "formats=dashy" + concurrent fragments).
#   0      = automatic: chosen from the container's CPU limit and RAM (logged at start-up)  [default]
#   1      = the old behaviour: a single connection
#   2..16  = fixed number of connections
# If the parallel attempt fails, the download is retried once the old way automatically.
YTDLP_CONCURRENT_FRAGMENTS = max(0, min(16, _get_int("YTDLP_CONCURRENT_FRAGMENTS", 0)))

# Chunk size (MB) of ranged requests on the single-connection path. 0 = automatic (10 MB, the size
# YouTube serves without throttling). Bigger values are only worth trying on non-YouTube sources.
YTDLP_CHUNK_SIZE_MB = max(0, min(64, _get_int("YTDLP_CHUNK_SIZE_MB", 0)))

# yt-dlp's Python API does NOT retry by default (retries = 0); these switch it on.
# Retries of one request / one fragment, with exponential back-off (1 s, 2 s, 4 s ... max 30 s).
YTDLP_RETRIES = max(1, min(50, _get_int("YTDLP_RETRIES", 10)))
# Seconds without a single byte before a connection counts as dead (then it is retried).
YTDLP_SOCKET_TIMEOUT = max(5, min(300, _get_int("YTDLP_SOCKET_TIMEOUT", 30)))
# Whole-download attempts after a network error (partial files are kept and resumed).
DOWNLOAD_ATTEMPTS = max(1, min(10, _get_int("DOWNLOAD_ATTEMPTS", 3)))

# After a download: check the file is complete (ffprobe can read it, the end of the file is
# really there, duration / quality match what was asked). A bad file is never sent.
VERIFY_DOWNLOAD = _get_bool("VERIFY_DOWNLOAD", True)

# Before a download: compare the free disk space with the estimated size and stop with a clear
# message instead of failing half-way. DISK_MARGIN_MB is extra room kept free on top of the estimate.
CHECK_DISK_SPACE = _get_bool("CHECK_DISK_SPACE", True)
DISK_MARGIN_MB = max(0, _get_int("DISK_MARGIN_MB", 300))

# x264 preset used ONLY when REENCODE_H264=1 (see above).
# Faster presets encode much quicker but make a bigger file: ultrafast > superfast > veryfast
# (default, same as before) > faster > fast > medium. Small / shared-CPU hosts: try "ultrafast".
_X264_PRESETS = ("ultrafast", "superfast", "veryfast", "faster", "fast", "medium", "slow", "slower", "veryslow")
FFMPEG_PRESET = os.environ.get("FFMPEG_PRESET", "veryfast").strip().lower()
if FFMPEG_PRESET not in _X264_PRESETS:
    FFMPEG_PRESET = "veryfast"

# Threads ffmpeg may use for that optional re-encode. 0 = automatic: the container's real CPU limit
# when one is set (a 0.5 CPU container on a 32-core host would otherwise start dozens of x264
# threads), otherwise ffmpeg's own choice.
FFMPEG_THREADS = max(0, _get_int("FFMPEG_THREADS", 0))

# ── Telegram upload tuning ─────────────────────────────────────────────
# Pyrogram: how many updates may be handled at once. A running (or queued) download/upload job
# keeps one of them busy for its whole duration; when all are busy the bot stops answering
# new links and Cancel taps. Pyrogram's own default is only (CPU count + 4).
TG_WORKERS = max(4, _get_int("TG_WORKERS", 32))

# Pyrogram: how many files may be uploaded at the same time. Pyrogram's default is 1, i.e. all
# users' uploads are queued one behind the other. 0 = same as MAX_CONCURRENT_DOWNLOADS.
TG_MAX_CONCURRENT_TRANSMISSIONS = max(1, _get_int("TG_MAX_CONCURRENT_TRANSMISSIONS", 0) or MAX_CONCURRENT_DOWNLOADS)

# Connections used to upload ONE big file (> 10 MB), each with 4 parts in flight.
#   0   = stock pyrofork uploader (one connection, no retry of single parts) - only as a fallback
#   1-8 = the pooled uploader: parts are sent over this many connections, a failed part is retried
#         (Timeout / Connection / OS errors, FloodWait) and the upload never ends half-sent.
# Telegram's part size is already at its maximum (512 KB), so more parts in flight - i.e. more
# connections - is the only way to fill a long-latency link.
TG_UPLOAD_SESSIONS = max(0, min(8, _get_int("TG_UPLOAD_SESSIONS", 4)))

# How many extra times one failed upload (one part of a split file, or the whole file when it is
# not split) is tried again. Only that part is retried, never the whole job.
UPLOAD_RETRIES = max(1, min(10, _get_int("UPLOAD_RETRIES", 3)))

# Optional: force yt-dlp's YouTube player clients (comma separated, e.g. "default,web_embedded").
# Leave empty (recommended): the bot then tries yt-dlp's own defaults first and falls back to
# a couple of other client sets when YouTube only hands back a single 360p stream.
YT_PLAYER_CLIENTS = os.environ.get("YT_PLAYER_CLIENTS", "").strip()

# Directory Pyrogram persists its session file in. Point this at a mounted
# persistent volume on hosts with an ephemeral filesystem (e.g. Render disk),
# so the bot doesn't re-run Telegram's sign_in_bot RPC on every restart —
# repeating that RPC too often triggers a FLOOD_WAIT from Telegram.
SESSION_DIR = os.environ.get("SESSION_DIR", ".")

# ── Misc ────────────────────────────────────────────────────────────────
BOT_NAME = os.environ.get("BOT_NAME", "YT Downloader")
NEWS_CHANNEL_URL = os.environ.get("NEWS_CHANNEL_URL", "https://t.me/shinchan_update")
LOG_CHANNEL = _get_int("LOG_CHANNEL", 0)
FORCE_SUB_CHANNEL = _get_int("FORCE_SUB_CHANNEL", 0)
THUMB_DIR = os.environ.get("THUMB_DIR", "thumbnails")

os.makedirs(DOWNLOAD_DIR, exist_ok=True)
os.makedirs(THUMB_DIR, exist_ok=True)
os.makedirs(SESSION_DIR, exist_ok=True)
