import asyncio
import logging
import re
import shutil
import subprocess
import uuid
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import yt_dlp

from pyrogram import filters
from pyrogram.handlers import (
    MessageHandler,
    CallbackQueryHandler,
)
from pyrogram.types import (
    InlineKeyboardButton as Button,
    InlineKeyboardMarkup as Markup,
)

from services import variables as config


log = logging.getLogger(__name__)

DOWNLOAD_DIR = Path(config.DOWNLOAD_DIR)
DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)

SLOTS = asyncio.Semaphore(
    max(1, config.MAX_CONCURRENT_DOWNLOADS)
)

JOBS = {}
ACTIVE = set()
TASKS = set()

YOUTUBE_RE = re.compile(
    r"https?://(?:(?:www|m|music)\.)?"
    r"(?:youtube\.com|youtu\.be)/[^\s<>]+",
    re.I,
)

VIDEO_FORMATS = {
    "auto": "Original / MKV",
    "mkv": "MKV",
    "mp4": "MP4",
    "webm": "WebM",
}

AUDIO_FORMATS = {
    "auto": "Original",
    "m4a": "M4A / AAC",
    "opus": "Opus",
}

VIDEO_QUALITY = {
    "0": "Best available",
    "4320": "8K minimum",
    "2160": "4K minimum",
    "1440": "2K minimum",
    "1080": "1080p minimum",
    "720": "720p minimum",
}

AUDIO_QUALITY = {
    "0": "Best available",
    "128": "128 kbps minimum",
    "160": "160 kbps minimum",
    "192": "192 kbps minimum",
    "256": "256 kbps minimum",
}


class DownloadCancelled(Exception):
    pass


class QualityUnavailable(Exception):
    pass


def check_cancel(job):
    if job["cancelled"]:
        raise DownloadCancelled()


def get_options(job):
    def progress(data):
        check_cancel(job)

        total = (
            data.get("total_bytes")
            or data.get("total_bytes_estimate")
            or 0
        )

        downloaded = data.get("downloaded_bytes") or 0

        if total:
            job["progress"] = min(
                100,
                downloaded * 100 / total,
            )

    return {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "ignoreerrors": False,
        "continuedl": True,
        "retries": config.YTDLP_RETRIES,
        "fragment_retries": config.YTDLP_RETRIES,
        "socket_timeout": config.YTDLP_SOCKET_TIMEOUT,
        "concurrent_fragment_downloads": (
            config.YTDLP_CONCURRENT_FRAGMENTS or 4
        ),
        "http_chunk_size": (
            config.YTDLP_CHUNK_SIZE_MB or 10
        ) * 1024 * 1024,
        "js_runtimes": {"node": {}},
        "progress_hooks": [progress],
        "skip_unavailable_fragments": False,
        "format_sort_force": True,
        "format_sort": [
            "res",
            "fps",
            "hdr",
            "quality",
            "vbr",
            "abr",
            "asr",
        ],
    }


def video_rank(fmt):
    width = fmt.get("width") or 0
    height = fmt.get("height") or 0

    dynamic_range = fmt.get("dynamic_range") or ""

    hdr = {
        "DV": 5,
        "HDR12": 4,
        "HDR10+": 3,
        "HDR10": 2,
        "HLG": 1,
    }.get(dynamic_range, 0)

    return (
        min(width, height),
        width * height,
        fmt.get("fps") or 0,
        hdr,
        fmt.get("quality") or 0,
        fmt.get("vbr") or fmt.get("tbr") or 0,
    )


def audio_rank(fmt):
    return (
        fmt.get("language_preference") or 0,
        fmt.get("audio_channels") or 0,
        fmt.get("abr") or 0,
        fmt.get("asr") or 0,
    )


def select_formats(formats, job):
    usable = [
        f for f in formats
        if f.get("url")
        and not f.get("has_drm")
    ]

    videos = [
        f for f in usable
        if f.get("vcodec") not in (None, "none")
        and f.get("width")
        and f.get("height")
    ]

    audios = [
        f for f in usable
        if f.get("acodec") not in (None, "none")
        and f.get("vcodec") == "none"
    ]

    if not audios:
        audios = [
            f for f in usable
            if f.get("acodec") not in (None, "none")
        ]

    if not audios:
        raise QualityUnavailable(
            "No usable audio stream was found."
        )

    audio = max(audios, key=audio_rank)

    minimum_audio = int(job["aq"])

    if minimum_audio:
        bitrate = audio.get("abr") or 0

        if bitrate < minimum_audio:
            raise QualityUnavailable(
                f"Audio below the requested "
                f"{minimum_audio} kbps minimum."
            )

    audio_codec = audio.get("acodec") or ""

    if job["af"] == "m4a":
        if not audio_codec.startswith(("mp4a", "aac")):
            raise QualityUnavailable(
                "The highest-quality audio is not AAC. "
                "Choose Original to avoid conversion."
            )

    if job["af"] == "opus":
        if not audio_codec.startswith("opus"):
            raise QualityUnavailable(
                "The highest-quality audio is not Opus. "
                "Choose Original to preserve quality."
            )

    if job["mode"] == "audio":
        return None, audio

    if not videos:
        raise QualityUnavailable(
            "No usable video stream was found."
        )

    video = max(videos, key=video_rank)

    resolution = min(
        video["width"],
        video["height"],
    )

    minimum_video = int(job["vq"])

    if resolution < minimum_video:
        raise QualityUnavailable(
            f"Requested minimum: {minimum_video}p. "
            f"Highest available: {resolution}p."
        )

    return video, audio


def playlist_entries(url, job):
    opts = get_options(job)

    opts.update({
        "extract_flat": "in_playlist",
        "noplaylist": False,
        "skip_download": True,
        "playlistend": max(
            1, config.MAX_PLAYLIST_ITEMS
        ),
    })

    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(
            url,
            download=False,
        )

    if not info:
        raise RuntimeError("Playlist unavailable.")

    entries = []

    for item in info.get("entries") or []:
        check_cancel(job)

        if not item:
            continue

        video_id = item.get("id")

        if video_id and re.fullmatch(
            r"[\w-]{11}", video_id
        ):
            entries.append(
                "https://www.youtube.com/watch?v="
                + video_id
            )

    if not entries:
        raise RuntimeError(
            "No playable playlist entries found."
        )

    return entries


def run_ffmpeg(arguments, job):
    check_cancel(job)

    process = subprocess.Popen(
        [
            "ffmpeg",
            "-nostdin",
            "-hide_banner",
            "-loglevel", "error",
            "-y",
            *arguments,
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )

    while True:
        try:
            _, error = process.communicate(timeout=1)
            break
        except subprocess.TimeoutExpired:
            if job["cancelled"]:
                process.kill()
                process.communicate()
                raise DownloadCancelled()

    if process.returncode:
        log.error(
            "FFmpeg failed: %s",
            error.decode(errors="replace")[-1500:],
        )

        raise QualityUnavailable(
            "The selected container cannot preserve "
            "the original streams. Choose Original/MKV."
        )


def download_item(url, folder, job):
    check_cancel(job)

    opts = get_options(job)

    opts.update({
        "outtmpl": str(
            folder / "%(format_id)s.%(ext)s"
        ),
        "format": "bv*+ba/b",
        "fixup": "never",
    })

    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(
            url,
            download=False,
        )

        if not info:
            raise RuntimeError(
                "Unable to retrieve media information."
            )

        if info.get("is_live"):
            raise RuntimeError(
                "Active livestreams are not supported."
            )

        video, audio = select_formats(
            info.get("formats") or [],
            job,
        )

        selected = [audio]

        if video:
            selected.insert(0, video)

        unique = {
            f["format_id"]: f
            for f in selected
        }

        if config.CHECK_DISK_SPACE:
            estimated = sum(
                f.get("filesize")
                or f.get("filesize_approx")
                or 0
                for f in unique.values()
            )

            required = (
                estimated * 2
                + config.DISK_MARGIN_MB * 1024 * 1024
            )

            if shutil.disk_usage(folder).free < required:
                raise RuntimeError(
                    "Insufficient disk space for "
                    "the original-quality download."
                )

        paths = {}

        for fmt_id, fmt in unique.items():
            check_cancel(job)

            stream = {
                **info,
                **fmt,
            }

            stream.pop("requested_formats", None)
            stream.pop("requested_downloads", None)

            stream["_type"] = "video"

            expected = Path(
                ydl.prepare_filename(stream)
            )

            ydl.process_info(stream)

            if not expected.exists():
                raise RuntimeError(
                    "Downloaded stream was not found."
                )

            paths[fmt_id] = expected

    check_cancel(job)

    audio_path = paths[audio["format_id"]]
    title = info.get("title") or info["id"]

    if job["mode"] == "audio":
        codec = audio.get("acodec") or ""

        if codec.startswith("opus"):
            extension = "opus"
        elif codec.startswith(("aac", "mp4a")):
            extension = "m4a"
        else:
            extension = "mka"

        output = folder / f"media.{extension}"

        run_ffmpeg(
            [
                "-i", str(audio_path),
                "-map", "0:a:0",
                "-vn",
                "-c:a", "copy",
                str(output),
            ],
            job,
        )

        quality = (
            f"{codec} • "
            f"{audio.get('abr') or '?'} kbps"
        )

    else:
        video_path = paths[video["format_id"]]

        extension = (
            "mkv"
            if job["vf"] == "auto"
            else job["vf"]
        )

        output = folder / f"media.{extension}"

        args = [
            "-i", str(video_path),
            "-i", str(audio_path),
            "-map", "0:v:0",
            "-map", "1:a:0",
            "-c:v", "copy",
            "-c:a", "copy",
        ]

        if extension == "mp4":
            args.extend([
                "-movflags", "+faststart",
            ])

        args.append(str(output))

        run_ffmpeg(args, job)

        quality = (
            f"{video['width']}×{video['height']} • "
            f"{video.get('fps') or '?'} FPS • "
            f"{video.get('vcodec')}"
        )

    if not output.exists() or not output.stat().st_size:
        raise RuntimeError("Output file is empty.")

    for path in paths.values():
        path.unlink(missing_ok=True)

    return output, title, quality


def copy_part(source, destination, offset, size, job):
    remaining = size

    with source.open("rb") as src:
        src.seek(offset)

        with destination.open("wb") as dst:
            while remaining:
                check_cancel(job)

                chunk = src.read(
                    min(8 * 1024 * 1024, remaining)
                )

                if not chunk:
                    raise IOError(
                        "Unexpected end of source file."
                    )

                dst.write(chunk)
                remaining -= len(chunk)


async def upload_file(
    client,
    job,
    path,
    title,
    quality,
):
    limit_mb = min(
        config.SPLIT_SIZE_MB,
        3950 if config.ACCOUNT_IS_PREMIUM else 1950,
    )

    limit = limit_mb * 1024 * 1024
    size = path.stat().st_size

    total = (size + limit - 1) // limit

    safe_title = re.sub(
        r'[\\/:*?"<>|\x00-\x1f]',
        "_",
        title,
    )[:120] or "YouTube"

    async def progress(current, total_bytes):
        if job["cancelled"]:
            client.stop_transmission()

    for number in range(total):
        check_cancel(job)

        if total == 1:
            current = path
            filename = safe_title + path.suffix
        else:
            current = path.with_name(
                f"part.{number + 1:04d}"
            )

            await asyncio.to_thread(
                copy_part,
                path,
                current,
                number * limit,
                min(limit, size - number * limit),
                job,
            )

            filename = (
                f"{safe_title}{path.suffix}."
                f"{number + 1:04d}"
            )

        caption = (
            f"{title[:500]}\n\n"
            f"Quality: {quality}\n"
            "Original streams • No re-encoding"
        )

        if total > 1:
            caption += (
                f"\nPart {number + 1}/{total}"
                "\nJoin all parts in numerical order "
                "before playback."
            )

        try:
            result = await client.send_document(
                chat_id=job["chat"],
                document=str(current),
                file_name=filename,
                caption=caption,
                parse_mode=None,
                force_document=True,
                progress=progress,
            )

            check_cancel(job)

            if result is None:
                raise RuntimeError("Upload interrupted.")

        finally:
            if current != path:
                current.unlink(missing_ok=True)


def cancel_menu(key):
    return Markup([
        [
            Button(
                "✖ Cancel",
                callback_data=f"yt:{key}:cancel",
            )
        ]
    ])


def settings_menu(key, job):
    def button(label, action):
        return Button(
            label,
            callback_data=f"yt:{key}:{action}",
        )

    rows = [
        [
            button(
                "🎬 Video" + (
                    " ✓" if job["mode"] == "video"
                    else ""
                ),
                "video",
            ),
            button(
                "🎵 Audio" + (
                    " ✓" if job["mode"] == "audio"
                    else ""
                ),
                "audio",
            ),
        ]
    ]

    if job["has_playlist"]:
        rows.append([
            button(
                "📚 Playlist" if job["playlist"]
                else "🎞 Single video",
                "playlist",
            )
        ])

    if job["mode"] == "video":
        rows.extend([
            [
                button(
                    "🎥 " + VIDEO_FORMATS[job["vf"]],
                    "vf",
                ),
            ],
            [
                button(
                    "📺 " + VIDEO_QUALITY[job["vq"]],
                    "vq",
                ),
            ],
        ])

    rows.extend([
        [
            button(
                "🎧 " + AUDIO_FORMATS[job["af"]],
                "af",
            )
        ],
        [
            button(
                "🔊 " + AUDIO_QUALITY[job["aq"]],
                "aq",
            )
        ],
        [
            button("⬇ Download", "start"),
            button("✖ Cancel", "cancel"),
        ],
    ])

    return Markup(rows)


def cycle(options, current):
    values = list(options)
    index = values.index(current)
    return values[(index + 1) % len(values)]


async def receive_url(client, message):
    if not message.from_user:
        return

    match = YOUTUBE_RE.search(message.text or "")

    if not match:
        return

    url = match.group(0).rstrip(".,)!]")

    parsed = urlparse(url)
    query = parse_qs(parsed.query)

    has_playlist = (
        bool(query.get("list"))
        or parsed.path == "/playlist"
    )

    key = uuid.uuid4().hex[:12]

    job = {
        "owner": message.from_user.id,
        "chat": message.chat.id,
        "url": url,
        "mode": "video",
        "vf": "auto",
        "af": "auto",
        "vq": "0",
        "aq": "0",
        "has_playlist": has_playlist,
        "playlist": parsed.path == "/playlist",
        "cancelled": False,
        "running": False,
        "progress": 0,
    }

    JOBS[key] = job

    await message.reply_text(
        "YouTube Downloader\n\n"
        "Choose video or audio.\n"
        "Tap a setting to cycle its options.\n\n"
        "Maximum source quality is preserved.\n"
        "Quality requirements never cause downscaling.",
        reply_markup=settings_menu(key, job),
    )

    async def expire():
        await asyncio.sleep(1800)

        current = JOBS.get(key)

        if current and not current["running"]:
            JOBS.pop(key, None)

    task = asyncio.create_task(expire())
    TASKS.add(task)
    task.add_done_callback(TASKS.discard)


async def execute_job(client, message, key, job):
    completed = 0
    failed = 0

    try:
        await message.edit_text(
            "⏳ Waiting for a download slot...",
            reply_markup=cancel_menu(key),
        )

        async with SLOTS:
            check_cancel(job)

            if job["playlist"]:
                await message.edit_text(
                    "📚 Reading playlist...",
                    reply_markup=cancel_menu(key),
                )

                urls = await asyncio.to_thread(
                    playlist_entries,
                    job["url"],
                    job,
                )
            else:
                urls = [job["url"]]

            for index, url in enumerate(urls, 1):
                check_cancel(job)

                folder = DOWNLOAD_DIR / (
                    uuid.uuid4().hex + "_parts"
                )

                folder.mkdir(parents=True)

                try:
                    await message.edit_text(
                        f"⬇ Downloading {index}/{len(urls)}\n"
                        "Selecting maximum native quality...",
                        reply_markup=cancel_menu(key),
                    )

                    path, title, quality = (
                        await asyncio.to_thread(
                            download_item,
                            url,
                            folder,
                            job,
                        )
                    )

                    check_cancel(job)

                    await message.edit_text(
                        f"⬆ Uploading {index}/{len(urls)}\n"
                        f"{quality}\n"
                        "No compression or downscaling.",
                        reply_markup=cancel_menu(key),
                    )

                    await upload_file(
                        client,
                        job,
                        path,
                        title,
                        quality,
                    )

                    completed += 1

                except DownloadCancelled:
                    raise

                except Exception as exc:
                    check_cancel(job)

                    failed += 1

                    log.exception(
                        "YouTube item %s failed", index
                    )

                    if len(urls) == 1:
                        raise

                    if isinstance(exc, QualityUnavailable):
                        reason = str(exc)
                    else:
                        reason = "Download or upload failed."

                    await client.send_message(
                        job["chat"],
                        f"⚠ Item {index}: {reason}",
                        parse_mode=None,
                    )

                finally:
                    await asyncio.to_thread(
                        shutil.rmtree,
                        folder,
                        True,
                    )

        await message.edit_text(
            "✅ Processing finished\n\n"
            f"Completed: {completed}\n"
            f"Failed: {failed}\n"
            "Resolution reduction: None"
        )

    except DownloadCancelled:
        await message.edit_text(
            "✖ Download cancelled."
        )

    except QualityUnavailable as exc:
        await message.edit_text(
            f"⚠ {exc}",
            parse_mode=None,
        )

    except Exception:
        log.exception("YouTube job failed")

        await message.edit_text(
            "❌ Download failed.\n"
            "The source may be unavailable, disk space "
            "may be insufficient, or the selected format "
            "may be incompatible.\n\n"
            "No lower-quality fallback was used."
        )

    finally:
        JOBS.pop(key, None)
        ACTIVE.discard(job["owner"])


async def youtube_callback(client, query):
    _, key, action = query.data.split(":", 2)

    job = JOBS.get(key)

    if not job:
        return await query.answer(
            "This download menu has expired.",
            show_alert=True,
        )

    if query.from_user.id != job["owner"]:
        return await query.answer(
            "This download belongs to another user.",
            show_alert=True,
        )

    if action == "cancel":
        job["cancelled"] = True

        await query.answer("Cancelling...")

        if not job["running"]:
            JOBS.pop(key, None)
            await query.message.edit_text(
                "✖ Cancelled."
            )

        return

    if job["running"]:
        return await query.answer(
            "Download already running."
        )

    if action == "start":
        if job["owner"] in ACTIVE:
            return await query.answer(
                "You already have an active download.",
                show_alert=True,
            )

        job["running"] = True
        ACTIVE.add(job["owner"])

        await query.answer("Download started.")

        task = asyncio.create_task(
            execute_job(
                client,
                query.message,
                key,
                job,
            )
        )

        TASKS.add(task)
        task.add_done_callback(TASKS.discard)

        return

    if action in ("video", "audio"):
        if job["mode"] == action:
            return await query.answer(
                "Already selected."
            )

        job["mode"] = action

    elif action == "playlist":
        if urlparse(job["url"]).path == "/playlist":
            return await query.answer(
                "This URL contains only a playlist.",
                show_alert=True,
            )

        job["playlist"] = not job["playlist"]

    elif action == "vf":
        job["vf"] = cycle(
            VIDEO_FORMATS, job["vf"]
        )

    elif action == "af":
        job["af"] = cycle(
            AUDIO_FORMATS, job["af"]
        )

    elif action == "vq":
        job["vq"] = cycle(
            VIDEO_QUALITY, job["vq"]
        )

    elif action == "aq":
        job["aq"] = cycle(
            AUDIO_QUALITY, job["aq"]
        )

    else:
        return await query.answer(
            "Unknown option."
        )

    await query.answer()

    await query.message.edit_reply_markup(
        settings_menu(key, job)
    )


def register_youtube(bot):
    bot.add_handler(
        MessageHandler(
            receive_url,
            filters.private
            & filters.text
            & filters.regex(YOUTUBE_RE),
        ),
        group=20,
    )

    bot.add_handler(
        CallbackQueryHandler(
            youtube_callback,
            filters.regex(r"^yt:"),
        ),
        group=20,
    )
