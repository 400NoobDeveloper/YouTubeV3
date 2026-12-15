"""
plugins/xsettings.py — every command and handler that is not /botsettings or /usersettings.

  /start, /help, /privacy      start screen (+ the Usersetting button and its Back), help, privacy,
                               the Force Sub "check" button
  /stats, /broadcast           admin commands (ADMIN_IDS only)
  File / Video / Audio         quality / format list -> download -> upload
  /cancel_<id>, Refresh        buttons and commands of the live status message
  any other /command           removed from the chat

A finished download is checked (core/ytdlp_client.py), and if it is bigger than one Telegram upload
allows (helpers/utils.split_limit_bytes) it is cut into parts (helpers/splitter.py, stream copy, no
re-encoding) that are uploaded one after the other as "Part i/N". While part i uploads, part i+1 is
cut in the background. A part that fails is retried on its own; parts and the original are deleted
when the job ends, however it ends.

/botsettings (with the maintenance gate and the cookies upload) is in plugins/bsetting.py,
/usersettings is in plugins/usetting.py.
"""

import asyncio
import logging
import os
import random
import time
from contextlib import suppress

from pyrogram import Client, filters
from pyrogram.enums import ParseMode
from pyrogram.errors import MessageNotModified, RPCError
from pyrogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

from services import variables as config
from services.database import db
from core.log_channel import log_download_start, log_forward_file
from core.progress import ProgressTracker
from core.queue_manager import queue_manager
from core.thumbnail import fetch_video_thumbnail, thumbnail_path
from core.ytdlp_client import FormatUnavailableError, IncompleteDownloadError, QualityMismatchError, download
from helpers import messages, panel, splitter
from helpers import status as task_status
from helpers.force_sub import enforce, is_subscribed
from helpers.format_menu import MODES, formats_keyboard, formats_text, has_kind, type_keyboard, type_text
from helpers.utils import disk_needed_bytes, free_disk_bytes, human_eta, human_size, split_limit_bytes
from controls.bsetting import admin_filter
from controls.usetting import _usersetting_keyboard, _usersetting_text

log = logging.getLogger("bot")


# ═════════════════════════════════════════════════════════════════════════════
#  /start, /help, /privacy
# ═════════════════════════════════════════════════════════════════════════════

def _start_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton(messages.BTN_USERSETTING, callback_data="start:usersetting")]]
    )


def _start_text(client: Client) -> str:
    bot_name = client.me.first_name if client.me else config.BOT_NAME
    return messages.START_TEXT.format(bot_name=bot_name, news_channel=config.NEWS_CHANNEL_URL)


@Client.on_message(filters.command("start") & filters.private)
async def start_cmd(client: Client, message: Message):
    user = message.from_user
    if not await enforce(client, message):
        return
    await db.add_user(user.id, user.first_name or "there", user.username)
    # First /start: the start message is sent (replying to /start, which stays). /start again later:
    # the command is deleted and the existing panel is switched back to the start screen.
    await panel.show(client, message, _start_text(client), _start_keyboard(), anchor=True)


@Client.on_callback_query(filters.regex(r"^forcesub:check$"))
async def forcesub_check_cb(client: Client, query: CallbackQuery):
    if not query.from_user or not await is_subscribed(client, query.from_user.id):
        await query.answer(messages.FORCE_SUB_STILL_NOT_JOINED, show_alert=True)
        return
    await query.answer()
    try:
        await query.message.delete()
    except Exception:
        pass
    user = query.from_user
    await db.add_user(user.id, user.first_name or "there", user.username)
    sent = await client.send_message(
        query.message.chat.id,
        _start_text(client),
        reply_markup=_start_keyboard(),
    )
    panel.remember(sent)


@Client.on_callback_query(filters.regex(r"^start:usersetting$"))
async def start_usersetting_cb(client: Client, query: CallbackQuery):
    # Opens the User Settings panel by editing the /start message in place
    # (same way the /botsettings panels move between screens).
    with suppress(MessageNotModified):
        await query.message.edit_text(
            _usersetting_text(),
            reply_markup=_usersetting_keyboard(),
        )
    await query.answer()


@Client.on_callback_query(filters.regex(r"^start:home$"))
async def start_home_cb(client: Client, query: CallbackQuery):
    # "Back" on the User Settings panel -> back to the /start message.
    with suppress(MessageNotModified):
        await query.message.edit_text(
            _start_text(client),
            reply_markup=_start_keyboard(),
        )
    await query.answer()


@Client.on_message(filters.command("help") & filters.private)
async def help_cmd(client: Client, message: Message):
    await panel.show(client, message, messages.HELP_TEXT, panel.back_keyboard())


@Client.on_message(filters.command("privacy") & filters.private)
async def privacy_cmd(client: Client, message: Message):
    await panel.show(client, message, messages.PRIVACY_TEXT, panel.back_keyboard())


# ═════════════════════════════════════════════════════════════════════════════
#  /stats, /broadcast (admins)
# ═════════════════════════════════════════════════════════════════════════════

@Client.on_message(filters.command("stats") & filters.private & admin_filter)
async def stats_cmd(client: Client, message: Message):
    users = await db.user_count()
    downloads = await db.download_count()
    queue = queue_manager.active_and_waiting()
    cookies_status = (
        messages.COOKIES_OK if os.path.exists(config.COOKIES_FILE) else messages.COOKIES_MISSING
    )
    await panel.show(
        client,
        message,
        messages.STATS_TEXT.format(
            users=users, downloads=downloads, queue=queue, cookies_status=cookies_status
        ),
        panel.back_keyboard(),
    )


@Client.on_message(filters.command("stats") & filters.private & ~admin_filter)
async def stats_denied(client: Client, message: Message):
    await panel.show(client, message, messages.NOT_ADMIN, panel.back_keyboard())


@Client.on_message(filters.command("broadcast") & filters.private & admin_filter)
async def broadcast_cmd(client: Client, message: Message):
    if not message.reply_to_message:
        await panel.show(client, message, messages.BROADCAST_USAGE, panel.back_keyboard())
        return

    user_ids = await db.all_user_ids()
    replied = message.reply_to_message          # keep it: the command message is deleted by panel.show
    status = await panel.show(client, message, messages.BROADCAST_STARTED.format(count=len(user_ids)))

    sent, failed = 0, 0
    for uid in user_ids:
        try:
            await replied.copy(uid)
            sent += 1
        except RPCError:
            failed += 1
        await asyncio.sleep(0.05)  # gentle flood-wait avoidance

    await status.edit_text(
        messages.BROADCAST_DONE.format(sent=sent, failed=failed), reply_markup=panel.back_keyboard()
    )


@Client.on_message(filters.command("broadcast") & filters.private & ~admin_filter)
async def broadcast_denied(client: Client, message: Message):
    await panel.show(client, message, messages.NOT_ADMIN, panel.back_keyboard())


# ═════════════════════════════════════════════════════════════════════════════
#  File / Video / Audio -> quality list -> download + upload
# ═════════════════════════════════════════════════════════════════════════════

_bg_tasks: set = set()


def _bg(coro) -> None:
    """Run `coro` in the background so the job does not wait for it: status edits (a Telegram
    round trip each, plus a 1 s sleep when the stats baseline is stale) and log-channel posts.
    push() already ignores a call while an edit is in flight and never raises."""
    task = asyncio.ensure_future(coro)
    _bg_tasks.add(task)

    def _done(t):
        _bg_tasks.discard(t)
        if not t.cancelled() and t.exception() is not None:
            log.debug("background task failed: %s", t.exception())

    task.add_done_callback(_done)


def _send_mode_keyboard(key: str, idx: int, kind: str) -> InlineKeyboardMarkup:
    primary = (
        InlineKeyboardButton(messages.BTN_SEND_VIDEO, callback_data=f"dlgo:{key}:{idx}:video")
        if kind == "video"
        else InlineKeyboardButton(messages.BTN_SEND_AUDIO, callback_data=f"dlgo:{key}:{idx}:audio")
    )
    file_mode = "video" if kind == "video" else "audio"
    return InlineKeyboardMarkup(
        [
            [primary, InlineKeyboardButton(messages.BTN_SEND_FILE, callback_data=f"dlgo:{key}:{idx}:document:{file_mode}")],
            [InlineKeyboardButton("ᴄᴀɴᴄᴇʟ", callback_data=f"cancel:{key}")],
        ]
    )


@Client.on_callback_query(filters.regex(r"^cancel:"))
async def cancel_cb(client: Client, query: CallbackQuery):
    _, key = query.data.split(":", 1)
    await db.delete_cached_video(key)
    await query.message.edit_text(messages.LINK_EXPIRED)
    await query.answer()


@Client.on_callback_query(filters.regex(r"^ftype:"))
async def type_cb(client: Client, query: CallbackQuery):
    """Step 1 -> step 2: File / Video / Audio tapped, show the quality / format list."""
    _, key, mode = query.data.split(":", 2)
    cached = await db.get_cached_video(key)
    if not cached or mode not in MODES:
        await query.message.edit_text(messages.LINK_EXPIRED)
        await query.answer()
        return

    formats = cached["formats"]
    if mode in ("video", "audio") and not has_kind(formats, mode):
        await query.answer(messages.NO_FORMATS_FOR_TYPE.format(kind=mode), show_alert=True)
        return

    await query.answer()
    await query.message.edit_text(
        formats_text(mode, cached.get("title", ""), formats),
        reply_markup=formats_keyboard(key, formats, mode),
    )


@Client.on_callback_query(filters.regex(r"^fback:"))
async def type_back_cb(client: Client, query: CallbackQuery):
    """Back from the quality / format list -> File / Video / Audio."""
    _, key = query.data.split(":", 1)
    cached = await db.get_cached_video(key)
    if not cached:
        await query.message.edit_text(messages.LINK_EXPIRED)
        await query.answer()
        return
    await query.answer()
    await query.message.edit_text(
        type_text(cached.get("title", ""), human_eta(cached.get("duration") or 0)),
        reply_markup=type_keyboard(key, cached["formats"]),
    )


# (older messages that still carry the previous one-step format buttons keep working)
@Client.on_callback_query(filters.regex(r"^dl:"))
async def download_cb(client: Client, query: CallbackQuery):
    _, key, idx_str = query.data.split(":", 2)
    idx = int(idx_str)

    cached = await db.get_cached_video(key)
    if not cached:
        await query.message.edit_text(messages.LINK_EXPIRED)
        await query.answer()
        return

    formats = cached["formats"]
    if idx >= len(formats):
        await query.message.edit_text(messages.LINK_EXPIRED)
        await query.answer()
        return

    fmt = formats[idx]
    await query.answer()

    await query.message.edit_text(
        messages.CHOOSE_SEND_MODE.format(title=cached.get("title", ""), quality=fmt["label"]),
        reply_markup=_send_mode_keyboard(key, idx, fmt["kind"]),
    )


# ── delivering a file: one upload, or several parts ───────────────────────

_TRANSIENT_RPC_NAMES = {"InternalServerError", "ServiceUnavailable", "BadMsgNotification", "Timeout", "UploadError"}
_FLOOD_WAIT_CAP = 300       # longest 420 wait that is sat out at this level (s)


class _PartFailed(Exception):
    """A part (or the single file) could not be sent even after retrying."""

    def __init__(self, index: int, total: int, attempts: int, cause: BaseException | None):
        super().__init__(f"part {index}/{total} failed after {attempts} attempts: {cause!r}")
        self.index, self.total, self.attempts, self.cause = index, total, attempts, cause


def _flood_wait(exc: BaseException) -> float | None:
    """Seconds Telegram asks us to wait, for any 420 error (FloodWait, FloodPremiumWait ...)."""
    if getattr(exc, "CODE", None) == 420:
        try:
            return max(1.0, float(getattr(exc, "value", None)))
        except (TypeError, ValueError):
            return 10.0
    return None


def _is_retryable(exc: BaseException) -> bool:
    """Network-type trouble that is worth trying again; anything else (bad chat, file too big,
    a programming error ...) is raised as it is."""
    if isinstance(exc, (FileNotFoundError, PermissionError)):
        return False
    if isinstance(exc, (asyncio.TimeoutError, TimeoutError, ConnectionError, OSError, EOFError)):
        return True
    return type(exc).__name__ in _TRANSIENT_RPC_NAMES or getattr(exc, "CODE", 0) in (500, 502, 503, 504)


def _is_disk_full(exc: BaseException) -> bool:
    return (isinstance(exc, OSError) and getattr(exc, "errno", None) == 28) or "no space left on device" in str(exc).lower()


async def _sleep_unless_cancelled(task, seconds: float) -> None:
    end = time.monotonic() + seconds
    while time.monotonic() < end and not task.cancelled:
        await asyncio.sleep(max(0.0, min(1.0, end - time.monotonic())))


async def _send_with_retries(task, index: int, total: int, call):
    """Run `call()` (one send_video / send_audio / send_document) until Telegram confirms it.

    Network errors (Timeout, Connection, OS) and flood waits are retried - only THIS upload, the
    parts before it are done and the ones after it are not touched. The uploader (bot.py) resumes
    where the failed attempt stopped, so a retry only sends what Telegram does not have yet.
    Returns None when the user cancelled. Raises _PartFailed when the retries are used up, or the
    original exception when it is not a network problem."""
    attempts = config.UPLOAD_RETRIES + 1
    last: BaseException | None = None
    for attempt in range(1, attempts + 1):
        if task.cancelled:
            return None
        try:
            msg = await call()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if task.cancelled:
                return None
            last = exc
            wait = _flood_wait(exc)
            if wait is None and not _is_retryable(exc):
                raise
            if attempt == attempts or (wait is not None and wait > _FLOOD_WAIT_CAP):
                break
            delay = wait + 1 if wait is not None else min(30.0, 2.0 ** attempt) * random.uniform(0.8, 1.2)
            log.warning("upload of part %d/%d failed (%s: %s) - try %d/%d in %.0f s",
                        index, total, type(exc).__name__, str(exc)[:120], attempt + 1, attempts, delay)
            await _sleep_unless_cancelled(task, delay)
            continue
        if msg is None:
            if task.cancelled:
                return None
            last = RuntimeError("Telegram did not confirm the upload")
            if attempt == attempts:
                break
            await _sleep_unless_cancelled(task, 2.0)
            continue
        return msg
    raise _PartFailed(index, total, attempt, last)


async def _send_once(client, chat_id, task, *, part, split, send_as, kind, caption, thumb, duration, on_progress, marks):
    """One send_* call for one file / part. Same calls and arguments as before for a single file;
    parts additionally get a readable file name, their own duration / size and plain-text captions."""
    common = {"caption": caption, "progress": on_progress}
    if split:
        common["parse_mode"] = ParseMode.DISABLED          # titles are shown exactly as they are
        common["file_name"] = part.name

    if send_as == "document":
        return await client.send_document(chat_id, part.path, thumb=thumb, **common)

    if kind == "audio":
        if split and part.duration:
            common["duration"] = int(part.duration)
        return await client.send_audio(chat_id, part.path, **common)

    video = {
        "duration": int(part.duration) if (split and part.duration) else duration,
        "supports_streaming": True,
    }
    if part.width and part.height:
        video["width"], video["height"] = part.width, part.height
    try:
        return await client.send_video(chat_id, part.path, thumb=thumb, **video, **common)
    except Exception as exc:
        # a thumbnail Telegram refuses must not cost the video; network trouble is retried by the caller
        if thumb is not None and not task.cancelled and not _is_retryable(exc) and _flood_wait(exc) is None:
            marks[0] = None                                 # the speed log then measures the second attempt only
            return await client.send_video(chat_id, part.path, thumb=None, **video, **common)
        raise


class _SingleSource:
    """A file that is sent as it is."""

    def __init__(self, part):
        self.total = 1
        self._part = part

    async def get(self, index):
        return self._part

    def done(self, part):
        pass

    def abort(self):
        pass


class _PlanSource:
    """The parts of a split file, cut one at a time when asked for."""

    def __init__(self, plan, task):
        self.total = plan.total
        self._plan, self._task, self._aborted = plan, task, False

    async def get(self, index):
        return await self._plan.prepare(index, lambda: self._task.cancelled or self._aborted)

    def done(self, part):
        self._plan.release_part(part)           # uploaded: free its disk space now

    def abort(self):
        self._aborted = True                    # stops a cut that is still running in the background


async def _deliver(client, chat_id, task, *, source, send_as, kind, title, duration, thumb, on_progress, marks, forward=None):
    """Upload every part of `source` in order. While part i uploads, part i+1 is prepared in the
    background. Returns the sent messages (fewer than source.total only when the user cancelled)."""
    total = source.total
    split = total > 1
    sent = []
    nxt = asyncio.ensure_future(source.get(1))
    try:
        for index in range(1, total + 1):
            try:
                part = await nxt
            except splitter.SplitCancelled:
                raise
            except splitter.MediaError as exc:
                raise _PartFailed(index, total, 2, exc) from exc
            nxt = asyncio.ensure_future(source.get(index + 1)) if index < total else None
            if task.cancelled:
                break

            if split:
                task.name = f"{title} (Part {index}/{total})"
            task.begin("Upload", done=0, total=part.size)
            _bg(task_status.push(task))
            marks[0] = None
            caption = messages.PART_CAPTION.format(title=title, index=index, total=total) if split else title

            msg = await _send_with_retries(
                task, index, total,
                lambda part=part, caption=caption: _send_once(
                    client, chat_id, task, part=part, split=split, send_as=send_as, kind=kind,
                    caption=caption, thumb=thumb, duration=duration, on_progress=on_progress, marks=marks,
                ),
            )
            if msg is None:                     # cancelled
                break

            if marks[0] is not None and part.size:
                secs = max(time.monotonic() - marks[0], 1e-3)
                log.info("SPEED upload%s: %.1f MB in %.1fs = %.2f MB/s (first part sent -> Telegram confirmed)",
                         f" part {index}/{total}" if split else "", part.size / 1048576, secs, part.size / 1048576 / secs)
            sent.append(msg)
            if forward is not None:
                forward(msg, index, total)
            source.done(part)
    finally:
        source.abort()
        if nxt is not None:
            if not nxt.done():
                nxt.cancel()
            await asyncio.gather(nxt, return_exceptions=True)
    return sent


async def _choose_thumb(user_id: int, cached: dict):
    """Thumbnail: user custom > YouTube > None. Returns (thumb path, temp file to delete or None)."""
    custom = thumbnail_path(user_id)
    if os.path.exists(custom):
        return custom, None
    tmp = await fetch_video_thumbnail(cached.get("thumbnail") or "")
    return tmp, tmp


def _cleanup_files(paths, plan) -> None:
    """Runs in a worker thread: deleting a multi-GB file must not stall the event loop."""
    for path in paths:
        if path and os.path.exists(path):
            try:
                os.remove(path)
            except OSError:
                pass
    if plan is not None:
        plan.cleanup(remove_source=True)


def _error_text(exc: BaseException, fmt: dict) -> str:
    if isinstance(exc, FormatUnavailableError):
        return messages.QUALITY_UNAVAILABLE.format(quality=fmt.get("label", ""))
    if isinstance(exc, QualityMismatchError):
        return messages.QUALITY_MISMATCH.format(wanted=exc.wanted, actual=exc.actual)
    if isinstance(exc, IncompleteDownloadError):
        return messages.DOWNLOAD_INCOMPLETE.format(reason=str(exc)[:150])
    if isinstance(exc, _PartFailed):
        cause = (str(exc.cause)[:150] or type(exc.cause).__name__) if exc.cause is not None else "unknown error"
        if exc.total == 1:
            return messages.UPLOAD_FAILED.format(attempts=exc.attempts, error=cause)
        delivered = (messages.PARTS_DELIVERED.format(count=exc.index - 1, total=exc.total)
                     if exc.index > 1 else messages.PARTS_NONE_DELIVERED)
        return messages.PART_FAILED.format(index=exc.index, total=exc.total, attempts=exc.attempts,
                                           error=cause, delivered=delivered)
    if _is_disk_full(exc):
        return messages.DISK_FULL
    return messages.DOWNLOAD_FAILED.format(error=str(exc)[:200])


def _done_text(plan) -> str:
    """Final message: plain "Here you go" for one file, how to join the parts for a split one."""
    if plan is None:
        return messages.UPLOAD_DONE
    ext = plan.ext if plan.ext != ".bin" else ""
    if plan.join_kind == splitter.JOIN_MP3:
        return messages.SPLIT_DONE_MP3.format(total=plan.total)
    if plan.join_kind == splitter.JOIN_BINARY:
        return messages.SPLIT_DONE_BINARY.format(total=plan.total, ext=ext)
    return messages.SPLIT_DONE_CONCAT.format(total=plan.total, ext=ext or ".mp4")


@Client.on_callback_query(filters.regex(r"^dlgo:"))
async def download_go_cb(client: Client, query: CallbackQuery):
    parts = query.data.split(":")
    # dlgo:key:idx:send_as[:orig_kind]
    key = parts[1]
    idx = int(parts[2])
    send_as = parts[3]
    orig_kind = parts[4] if len(parts) > 4 else send_as

    cached = await db.get_cached_video(key)
    if not cached:
        await query.message.edit_text(messages.LINK_EXPIRED)
        await query.answer()
        return

    formats = cached["formats"]
    if idx >= len(formats):
        await query.message.edit_text(messages.LINK_EXPIRED)
        await query.answer()
        return

    fmt = formats[idx]
    await query.answer()

    file_path = None
    tmp_thumb_path = None
    plan = None

    async def on_queue_position(position: int):
        if position > 1:
            try:
                await query.message.edit_text(messages.QUEUE_POSITION.format(position=position))
            except Exception:
                pass

    ticket = await queue_manager.acquire(on_queue_position)
    task = None
    try:
        await query.message.edit_text(messages.DOWNLOAD_STARTED)

        # Is there room for it? (a download needs about twice its size at the peak: the separate
        # video and audio streams plus the merged file.) Say so now instead of failing half-way.
        estimated = int(fmt.get("filesize_approx") or 0)
        if config.CHECK_DISK_SPACE and estimated:
            needed = disk_needed_bytes(estimated, split_limit_bytes())
            free = free_disk_bytes()
            if free is not None and free < needed:
                log.warning("not enough disk space for %s: needs ~%s, %s free",
                            cached.get("url"), human_size(needed), human_size(free))
                await query.message.edit_text(messages.DISK_LOW.format(need=human_size(needed), free=human_size(free)))
                return

        # Stage 2 — log download started (in the background: no reason to delay the download)
        _bg(log_download_start(
            client,
            query.from_user,
            title=cached.get("title", ""),
            url=cached["url"],
            quality=fmt["label"],
            kind=fmt["kind"],
        ))

        task = task_status.start_task(
            query.message, query.from_user,
            name=cached.get("title", ""), url=cached["url"], action="Download",
        )
        _bg(task_status.push(task))     # first render right away, without holding the download back

        tracker = ProgressTracker(min_interval=task_status.UPDATE_INTERVAL, min_percent_delta=0)

        async def on_progress(downloaded, total, speed):
            task.update(downloaded, total, speed)     # always keep the real numbers current
            if tracker.should_update(downloaded / total * 100 if total else 0):
                await task_status.push(task)

        async def on_processing():
            # download finished, yt-dlp / ffmpeg is now merging or converting
            task.begin("Processing")
            await task_status.push(task)

        file_path = await download(
            cached["url"],
            fmt["format_id"],
            fmt["kind"],
            fmt.get("vcodec", ""),
            fmt.get("abr", 0),
            on_progress,
            audio_codec=fmt.get("codec") or "mp3",
            clients=cached.get("clients") or None,
            height=fmt.get("height", 0),
            status_hook=on_processing,
            cancel_check=lambda: task.cancelled,
            # the file must really be the quality that was chosen: never a lower one under its name
            expect_height=fmt.get("height", 0) if fmt["kind"] == "video" else 0,
        )

        if task.cancelled:                      # cancelled while yt-dlp / ffmpeg was merging
            await task_status.finish(task)
            await query.message.edit_text(task_status.TASK_CANCELLED)
            return

        size = os.path.getsize(file_path)
        log.info("download ready: %s (%.1f MB) — starting upload", file_path, size / (1024 * 1024))

        title = cached.get("title", "")
        url = cached["url"]
        kind = fmt["kind"]
        duration = int(cached.get("duration") or 0)
        chat_id = query.message.chat.id

        # ---- too big for one upload: cut it into parts (stream copy, nothing is re-encoded) -------
        limit = split_limit_bytes()
        if size > limit:
            task.begin("Processing")
            _bg(task_status.push(task))
            plan = await splitter.plan_split(file_path, kind, limit, title, config.DOWNLOAD_DIR,
                                             cancel_check=lambda: task.cancelled)
            if task.cancelled:
                await task_status.finish(task)
                await query.message.edit_text(task_status.TASK_CANCELLED)
                return
        if plan is not None:
            log.info("%s is %.2f GB: sending it in %d parts of at most %.0f MB",
                     file_path, size / 1073741824, plan.total, limit / 1048576)
            _bg(client.send_message(chat_id, messages.SPLIT_PLAN.format(
                size=human_size(size), limit=human_size(limit), parts=plan.total)))
            source = _PlanSource(plan, task)
        else:
            width = height = 0
            if kind == "video" and send_as != "document":
                try:                            # lets Telegram show the right shape before the video is opened
                    info = await asyncio.to_thread(splitter.probe_sync, file_path)
                    width, height = info.width, info.height
                except Exception:
                    pass
            source = _SingleSource(splitter.Part(1, 1, file_path, size, float(duration), width, height, ""))

        task.begin("Upload", done=0, total=size)
        _bg(task_status.push(task))

        upload_tracker = ProgressTracker(min_interval=task_status.UPDATE_INTERVAL, min_percent_delta=0)
        up_first = [None]       # time of the first upload progress tick (for the "SPEED upload" log)

        async def on_upload_progress(current, total):
            if up_first[0] is None:
                up_first[0] = time.monotonic()
            if task.cancelled:
                client.stop_transmission()      # makes send_video / send_audio / send_document stop
            task.update(current, total)
            # Pyrogram awaits this callback inside its upload loop, so the status edit goes to the
            # background: awaiting it here paused the upload for a Telegram round trip every time.
            if upload_tracker.should_update(current / total * 100 if total else 0):
                _bg(task_status.push(task))

        thumb = None
        if send_as == "document":
            if orig_kind == "video":
                thumb, tmp_thumb_path = await _choose_thumb(query.from_user.id, cached)
        elif kind != "audio":
            thumb, tmp_thumb_path = await _choose_thumb(query.from_user.id, cached)
        if plan is not None and not plan.playable_parts:
            # byte-range slices of a file are not media on their own: always send them as plain files
            send_as, thumb = "document", None

        def forward(msg, index, total):
            # Stage 3 — forward the sent message to log channel + info card (in the background)
            _bg(log_forward_file(
                client,
                query.from_user,
                from_chat_id=msg.chat.id,
                message_id=msg.id,
                title=title if total == 1 else f"{title} (Part {index}/{total})",
                url=url,
                quality=fmt["label"],
                kind=kind,
            ))

        sent = await _deliver(
            client, chat_id, task, source=source, send_as=send_as, kind=kind, title=title,
            duration=duration, thumb=thumb, on_progress=on_upload_progress, marks=up_first, forward=forward,
        )

        if len(sent) < source.total:            # cancelled before everything was sent
            await task_status.finish(task)
            await query.message.edit_text(task_status.TASK_CANCELLED)
            return

        log.info("upload finished: %s%s", title, f" ({source.total} parts)" if source.total > 1 else "")
        await db.log_download(query.from_user.id, cached["url"], fmt["format_id"])
        await task_status.finish(task)
        await query.message.edit_text(_done_text(plan))

    except Exception as e:
        cancelled = task is not None and task.cancelled
        if task is not None:
            await task_status.finish(task)
        if cancelled:
            log.info("task cancelled by the user: %s", cached.get("url"))
        else:
            log.exception("download/upload failed for %s", cached.get("url"))
        try:
            await query.message.edit_text(
                task_status.TASK_CANCELLED if cancelled else _error_text(e, fmt)
            )
        except Exception:
            pass
    finally:
        if task is not None:
            await task_status.finish(task)
        queue_manager.release(ticket)
        # delete the original, every part and the thumbnail - on success, failure and cancel alike
        # (in a worker thread, not awaited: it also runs when this handler is being torn down)
        asyncio.get_running_loop().run_in_executor(None, _cleanup_files, [file_path, tmp_thumb_path], plan)


@Client.on_callback_query(filters.regex(r"^sref:"))
async def status_refresh_cb(client: Client, query: CallbackQuery):
    """Refresh button of the live status message."""
    await task_status.refresh(query, query.data.split(":", 1)[1])


@Client.on_message(filters.private & filters.regex(r"^/cancel_([A-Za-z0-9]+)"))
async def cancel_task_cmd(client: Client, message: Message):
    """/cancel_<task id> line of the live status message."""
    if not message.from_user:
        return
    task_id = message.matches[0].group(1)
    # the /cancel_<id> line is removed from the chat; the answer shows for a few seconds
    await panel.notice(client, message, task_status.request_cancel(task_id, message.from_user.id))


# ═════════════════════════════════════════════════════════════════════════════
#  unknown /commands
# ═════════════════════════════════════════════════════════════════════════════

# Any other /command (typo, old command, ...) has no screen: it is just removed from the chat.
# Commands handled elsewhere are excluded; /cancel and /cancel_<id> clean up after themselves.
_HANDLED_COMMANDS = [
    "start", "help", "privacy", "usersetting", "usersettings",
    "botsettings", "botsetting", "bsetting", "bsettings", "stats", "broadcast",
]


@Client.on_message(
    filters.private
    & filters.incoming
    & filters.text
    & filters.regex(r"^/")
    & ~filters.command(_HANDLED_COMMANDS)
    & ~filters.regex(r"^/cancel_[A-Za-z0-9]+")
    & ~filters.command("cancel"),
    group=10,
)
async def unknown_command_cleanup(client: Client, message: Message):
    await panel.drop_command(message)
