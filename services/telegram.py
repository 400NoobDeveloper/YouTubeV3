"""
services/telegram.py — everything the Telegram side of the bot shares:

  • texts and button labels            (START_TEXT, BTN_*, ...)           used as `messages.X`
  • the one-panel-per-chat helper      (show, remember, back_keyboard...) used as `panel.show(...)`
  • force-subscribe check              (enforce, is_subscribed, channel...)
  • sc() text helper and thumbnail_path()

controls/*.py import this module under the names `messages` and `panel`.
"""

import asyncio
import logging
import os
from contextlib import suppress
from typing import Optional

from pyrogram import Client
from pyrogram.enums import ChatMemberStatus, ParseMode
from pyrogram.errors import MessageNotModified, UserNotParticipant
from pyrogram.types import InlineKeyboardButton, InlineKeyboardMarkup, Message

from services import database as store
from services import variables as config

log = logging.getLogger("bot")


def sc(text: str) -> str:
    """Pass text through unchanged (normal casing, no smallcaps); kept so `sc(...)` call sites work."""
    return text


def thumbnail_path(user_id: int) -> str:
    """Local file that holds a user's custom thumbnail."""
    return os.path.join(config.THUMB_DIR, f"{user_id}.jpg")


# ═════════════════════════════════════════════════════════════════════════════
#  texts and button labels
# ═════════════════════════════════════════════════════════════════════════════

START_TEXT = sc(
    "Hey there! My name is {bot_name} - I'm here to help you manage your "
    "groups! Use /help to find out how to use me to my full potential.\n\n"
    "Join my [news channel]({news_channel}) to get information on all the "
    "latest updates.\n\n"
    "Check /privacy to view the privacy policy, and interact with your data."
)

HELP_TEXT = sc(
    "How to use me:\n\n"
    "1. Send a YouTube video link.\n"
    "2. Tap File, Video or Audio.\n"
    "3. Pick the quality / format (video: 360p up to 4K, audio: MP3 or M4A).\n"
    "4. Wait while I download and upload it to you.\n\n"
    "Commands:\n"
    "/start — welcome message\n"
    "/help — this message\n"
    "/privacy — privacy policy\n"
    "/usersetting — manage your video thumbnail\n"
    "/stats — bot stats (admin only)\n"
    "/broadcast — broadcast a message (admin only)\n"
    "/botsetting — view bot config (admin only)"
)

PRIVACY_TEXT = sc(
    "**Privacy Policy**\n\n"
    "I only store what's needed to run the bot: your Telegram user ID, "
    "name, username, your saved video thumbnail (if you set one), and "
    "basic usage stats for admins. I don't share your data with anyone "
    "else.\n\n"
    "Use /usersetting to manage or remove your saved thumbnail at any time."
)

BTN_USERSETTING = "ᴜꜱᴇʀꜱᴇᴛᴛɪɴɢ"

INVALID_LINK = sc("That doesn't look like a valid YouTube link. Please send a proper YouTube URL.")

FETCHING_INFO = sc("Fetching video info, please wait...")

FETCH_FAILED = sc(
    "Couldn't fetch info for this video. It might be private, region-locked, "
    "age-restricted, or removed."
)

FETCHING_PLAYLIST = sc("Fetching playlist info, please wait...")

PLAYLIST_FETCH_FAILED = sc(
    "Couldn't fetch this playlist. It might be private, region-locked, or removed."
)

PLAYLIST_EMPTY = sc("This playlist has no downloadable videos.")

PLAYLIST_FOUND = sc(
    "**{title}**\n\n"
    "Found {count} videos{truncated}.\n\n"
    "Choose how you'd like to download them:"
)

PLAYLIST_TRUNCATED_NOTE = sc(" (showing first {limit})")

BTN_PLAYLIST_VIDEO = "ᴅᴏᴡɴʟᴏᴀᴅ ᴀʟʟ (ᴠɪᴅᴇᴏ)"
BTN_PLAYLIST_AUDIO = "ᴅᴏᴡɴʟᴏᴀᴅ ᴀʟʟ (ᴀᴜᴅɪᴏ)"

PLAYLIST_STARTED = sc("Starting playlist download — {count} videos queued.")

PLAYLIST_ITEM_PROGRESS = sc("**{title}**\n\nVideo {index}/{total}: {video_title}")

PLAYLIST_ITEM_DOWNLOADING = sc(
    "**{title}**\n\nVideo {index}/{total}: {video_title}\n\n"
    "**Downloading**\n{bar} {percent:.1f}%\n"
    "{done}/{total_size} — {speed}/s — ETA {eta}"
)

PLAYLIST_ITEM_UPLOADING = sc(
    "**{title}**\n\nVideo {index}/{total}: {video_title}\n\n"
    "**Uploading**\n{bar} {percent:.1f}%\n"
    "{done}/{total_size} — {speed}/s — ETA {eta}"
)

PLAYLIST_ITEM_FAILED = sc("Video {index}/{total} ({video_title}) failed: {error}")

PLAYLIST_DONE = sc("Playlist download finished. Sent: {sent}, Failed: {failed}")

PLAYLIST_CANCELLED = sc("Playlist download cancelled. Sent: {sent}, Failed: {failed}")

CHOOSE_FORMAT = sc("**{title}**\n\nDuration: {duration}\n\nChoose a format below:")

# Step 1 (File / Video / Audio) and step 2 (quality / format list) after a link is sent
CHOOSE_TYPE = sc("**{title}**\n\nDuration: {duration}\n\nChoose what you want to receive:")
CHOOSE_VIDEO_QUALITY = sc("**{title}**\n\nChoose the video quality:")
CHOOSE_AUDIO_FORMAT = sc("**{title}**\n\nChoose the audio format:")
CHOOSE_FILE_FORMAT = sc("**{title}**\n\nChoose the format (it will be sent as a file):")
NO_FORMATS_FOR_TYPE = sc("This video has no {kind} formats available.")

CHOOSE_SEND_MODE = sc("**{title}**\n\nQuality: {quality}\n\nHow should I send it?")

BTN_SEND_VIDEO = "🎥 ᴠɪᴅᴇᴏ"
BTN_SEND_AUDIO = "🎵 ᴀᴜᴅɪᴏ"
BTN_SEND_FILE = "📄 ꜰɪʟᴇ"

LINK_EXPIRED = sc("This link has expired. Please send the YouTube URL again.")

QUEUE_FULL = sc("Downloads are busy right now. You've been added to the queue — please wait.")

QUEUE_POSITION = sc("You're #{position} in the queue. I'll start your download shortly.")

DOWNLOAD_STARTED = sc("Starting download...")
PROCESSING = sc(
    "Download finished. Now processing the file (merging / converting)...\n\n"
    "This can take a few minutes for large or high-resolution videos."
)

DOWNLOAD_PROGRESS = sc(
    "**Downloading**\n{bar} {percent:.1f}%\n"
    "{done}/{total} — {speed}/s — ETA {eta}"
)

UPLOAD_PROGRESS = sc(
    "**Uploading**\n{bar} {percent:.1f}%\n"
    "{done}/{total} — {speed}/s — ETA {eta}"
)

FILE_TOO_LARGE = sc(
    "This file is {size:.1f}MB, which is above the {limit}MB limit I can upload. "
    "Try a lower quality format."
)

DOWNLOAD_FAILED = sc("Download failed: {error}")

UPLOAD_DONE = sc("Here you go! ✔")

# ── Disk space, quality and integrity checks ──────────────────────────────
DISK_LOW = sc(
    "There isn't enough free disk space for this download.\n\n"
    "Needed: about {need}\nFree: {free}\n\n"
    "Try a lower quality, or try again in a few minutes when other downloads have finished."
)
DISK_FULL = sc("The server ran out of disk space while downloading. Try a lower quality, or try again later.")
QUALITY_UNAVAILABLE = sc(
    "The {quality} stream isn't available for this video right now, so nothing was downloaded.\n\n"
    "I never switch to a lower quality on my own. Please choose another quality, or send the link again."
)
QUALITY_MISMATCH = sc(
    "I asked for {wanted}p but the file I got is only {actual}p, so I did not send it.\n\n"
    "Please try again, or choose another quality."
)
DOWNLOAD_INCOMPLETE = sc(
    "The downloaded file failed my completeness check ({reason}), so I did not send it. Please try again."
)

# ── Big files: sent as several parts ──────────────────────────────────────
SPLIT_NOTE = sc(
    "📦 Telegram takes at most {limit} per file, so the options marked 📦 "
    "are sent as several parts, one after the other."
)
BTN_FORMAT_PARTS = "{label} ({size} · 📦 {parts} parts)"

SPLIT_PLAN = sc(
    "📦 This file is {size} — more than Telegram allows in one file ({limit}). "
    "I'll send it as {parts} parts, one after the other."
)
PART_CAPTION = sc("{title}\n\n📦 Part {index}/{total}")

UPLOAD_FAILED = sc("Upload failed (tried {attempts}x): {error}")
PART_FAILED = sc(
    "Part {index}/{total} could not be sent (tried {attempts}x): {error}\n\n{delivered}"
)
PARTS_DELIVERED = sc("{count} of {total} parts were delivered.")
PARTS_NONE_DELIVERED = sc("No part was delivered.")

# shown after the last part; how to put the parts back together (every part also plays on its own)
SPLIT_DONE_CONCAT = sc(
    "Here you go! ✔\n\n"
    "All {total} parts were sent. Each part plays on its own.\n\n"
    "To join them into one file, put the parts in one folder, list them in order in a text file "
    "named list.txt (one line per part: file 'name of the part') and run:\n"
    "`ffmpeg -f concat -safe 0 -i list.txt -c copy full{ext}`"
)
SPLIT_DONE_MP3 = sc(
    "Here you go! ✔\n\n"
    "All {total} parts were sent. Each part plays on its own.\n\n"
    "To join them, put the parts in one folder, in order, and run:\n"
    "Windows: `copy /b part1.mp3+part2.mp3 full.mp3`\n"
    "Linux / macOS: `cat part1.mp3 part2.mp3 > full.mp3`"
)
SPLIT_DONE_BINARY = sc(
    "Here you go! ✔\n\n"
    "All {total} parts were sent. They are plain slices of one file and do not play on their own. "
    "Join them in order:\n"
    "Windows: `copy /b name{ext}.001+name{ext}.002 name{ext}`\n"
    "Linux / macOS: `cat name{ext}.* > name{ext}`"
)

COOKIES_OK = sc("cookies.txt is present and looks valid.")
COOKIES_MISSING = sc("cookies.txt is missing. Age-restricted / member-only videos will fail.")

NOT_ADMIN = sc("This command is for admins only.")

FORCE_SUB_TEXT = sc(
    "You need to join our channel before you can use this bot. Tap the "
    "button below to join, then tap **I've Joined**."
)
BTN_JOIN_CHANNEL = "📢 ᴊᴏɪɴ ᴄʜᴀɴɴᴇʟ"
BTN_JOINED = "✅ ɪ'ᴠᴇ ᴊᴏɪɴᴇᴅ"
FORCE_SUB_STILL_NOT_JOINED = sc("You haven't joined the channel yet. Please join first, then try again.")

STATS_TEXT = sc(
    "**Bot Stats**\n\n"
    "Total users: {users}\n"
    "Total downloads: {downloads}\n"
    "Active queue: {queue}\n"
    "Cookies status: {cookies_status}"
)

BROADCAST_USAGE = sc("Reply to a message with /broadcast to send it to all users.")
BROADCAST_STARTED = sc("Broadcast started to {count} users...")
BROADCAST_DONE = sc("Broadcast finished. Sent: {sent}, Failed: {failed}")

# ── user settings / thumbnail ───────────────────────────────────────────
BTN_THUMBNAILS = "ᴛʜᴜᴍʙɴᴀɪʟꜱ"
BTN_SET_THUMBNAIL = "ꜱᴇᴛ ᴛʜᴜᴍʙɴᴀɪʟ"
BTN_VIEW_THUMBNAIL = "ᴠɪᴇᴡ ᴛʜᴜᴍʙɴᴀɪʟ"
BTN_BACK = "ʙᴀᴄᴋ"

# Same layout as the /botsettings main panel (Variable / Description / closing line).
# The closing line has its line break written out on purpose, exactly like
# plugins/bsetting.py does, so this bubble gets the same width as the /botsettings one.
USER_SETTINGS_TEXT = sc(
    "Variable: USER_SETTINGS\n\n"
    "Description: Manage your personal settings (custom video thumbnail) "
    "of this bot from one place.\n\n"
    "Tap a button below to configure\n"
    "a setting."
)

# Thumbnails screen. {current} is "Set" or "Not set".
THUMBNAIL_PANEL_TEXT = sc(
    "Variable: THUMBNAIL\n\n"
    "Description: Custom cover attached to every video I send you. "
    "Set a new one, view your current one, or remove it. Default: None.\n\n"
    "Current Value: {current}\n\n"
    "Choose an action for the above\n"
    "setting."
)

SEND_THUMBNAIL_PROMPT = sc("Send me a photo now and I'll set it as your video thumbnail.")
THUMBNAIL_SAVED = sc("Thumbnail saved! It'll be used for your future video downloads.")
CURRENT_THUMBNAIL = sc("This is your current thumbnail.")
NO_THUMBNAIL = sc("You haven't set a thumbnail yet. Tap Set Thumbnail to add one.")

# ── bot settings (admin) ────────────────────────────────────────────────
BOT_SETTINGS_TEXT = sc(
    "**Bot Settings**\n\n"
    "Force-sub channel: {force_sub}\n"
    "Log channel: {log_channel}\n"
    "Max file size: {max_file_size}MB\n"
    "Max concurrent downloads: {max_concurrent}\n"
    "Cookies status: {cookies_status}"
)

BTN_UPLOAD_COOKIES_FILE = "ᴜᴘʟᴏᴀᴅ ᴄᴏᴏᴋɪᴇꜱ.ᴛxᴛ"
BTN_UPLOAD_COOKIES_B64 = "ᴘᴀꜱᴛᴇ ᴄᴏᴏᴋɪᴇꜱ_ʙ64"

SEND_COOKIES_FILE_PROMPT = sc(
    "Send me the cookies.txt file now, as a document (Netscape format). "
    "I'll use it for age-restricted / member-only videos.\n\n"
    "Send /cancel to abort."
)
SEND_COOKIES_B64_PROMPT = sc(
    "Paste the COOKIES_B64 value now as a plain text message (the same "
    "base64 string you'd use for the COOKIES_B64 env var).\n\n"
    "Send /cancel to abort."
)
COOKIES_SAVED = sc("Cookies file saved and ready to use.")
COOKIES_UPLOAD_CANCELLED = sc("Cookies upload cancelled.")
COOKIES_INVALID_FILE = sc(
    "That doesn't look like a valid cookies file. Please send a plain-text "
    "cookies.txt exported in Netscape format."
)
COOKIES_UPLOAD_TOO_LARGE = sc("That file is too large to be a cookies file. Please send a valid cookies.txt.")
COOKIES_INVALID_BASE64 = sc(
    "That doesn't look like valid base64-encoded cookies. Please paste the "
    "exact COOKIES_B64 value, or send the cookies.txt file as a document instead."
)


# ═════════════════════════════════════════════════════════════════════════════
#  one panel message per chat
# ═════════════════════════════════════════════════════════════════════════════

# chat_id -> message_id of that chat's live panel message
_panels: dict[int, int] = {}
_locks: dict[int, asyncio.Lock] = {}
_bg_tasks: set = set()          # keeps fire-and-forget tasks alive until they finish


def _lock(chat_id: int) -> asyncio.Lock:
    lock = _locks.get(chat_id)
    if lock is None:
        lock = _locks[chat_id] = asyncio.Lock()
    return lock


def _spawn(coro) -> asyncio.Task:
    task = asyncio.get_running_loop().create_task(coro)
    _bg_tasks.add(task)
    task.add_done_callback(_bg_tasks.discard)
    return task


async def _delete(message: Message) -> None:
    with suppress(Exception):           # already deleted / no right to delete: nothing to do
        await message.delete()


def remember(message: Optional[Message]) -> None:
    """Make `message` the live panel of its chat (used when a handler sends the start text itself)."""
    if message is not None and message.chat is not None:
        _panels[message.chat.id] = message.id


def forget(chat_id: int) -> None:
    _panels.pop(chat_id, None)


def back_keyboard() -> InlineKeyboardMarkup:
    """Back -> the start screen (handled by start:home in plugins/start.py)."""
    return InlineKeyboardMarkup([[InlineKeyboardButton(BTN_BACK, callback_data="start:home")]])


async def show(
    client: Client,
    command: Message,
    text: str,
    reply_markup: Optional[InlineKeyboardMarkup] = None,
    *,
    anchor: bool = False,
    **kwargs,
) -> Message:
    """Show `text` in the chat's panel in answer to the command message `command`.

    * A panel exists  -> the command is deleted and the panel is edited in place.
    * No panel (first /start, restart, panel deleted) -> a new panel is sent.
        anchor=True  (/start): the new panel replies to the command, which stays in the chat.
        anchor=False (others): the command is deleted and the panel is sent without a quote.
    Returns the panel message.
    """
    chat_id = command.chat.id
    async with _lock(chat_id):
        panel_id = _panels.get(chat_id)

        if panel_id is not None:
            delete_task = _spawn(_delete(command))          # delete and edit run at the same time
            try:
                result = await client.edit_message_text(
                    chat_id, panel_id, text, reply_markup=reply_markup, **kwargs
                )
                await delete_task
                return result
            except MessageNotModified:
                await delete_task
                with suppress(Exception):
                    return await client.get_messages(chat_id, panel_id)
                # fall through (very unlikely): send a fresh panel below
            except Exception as exc:                        # panel deleted / too old to edit
                log.debug("panel %s/%s cannot be edited (%r) - sending a new one", chat_id, panel_id, exc)
                await delete_task
            forget(chat_id)
            command_deleted = True
        else:
            command_deleted = False

        if anchor and not command_deleted:
            sent = await command.reply_text(text, reply_markup=reply_markup, quote=True, **kwargs)
        else:
            if not command_deleted:
                await _delete(command)
            sent = await client.send_message(chat_id, text, reply_markup=reply_markup, **kwargs)
        _panels[chat_id] = sent.id
        return sent


async def drop_command(message: Message) -> None:
    """A command that has no screen of its own: just remove it from the chat."""
    await _delete(message)


async def notice(client: Client, command: Message, text: str, seconds: float = 6.0) -> None:
    """Short answer to an action command (like /cancel): the command is deleted at once, the
    answer shows for a few seconds and goes away too, the panel stays untouched."""
    chat_id = command.chat.id
    await _delete(command)
    sent = await client.send_message(chat_id, text)

    async def _later() -> None:
        await asyncio.sleep(seconds)
        await _delete(sent)

    _spawn(_later())


# ═════════════════════════════════════════════════════════════════════════════
#  force-subscribe check
# ═════════════════════════════════════════════════════════════════════════════

# ── helpers shared with the /botsettings panel (plugins/bsetting.py) ────────

def int_or_str(raw: str):
    """'-100123' -> -100123, '@mychannel' -> '@mychannel', '' -> None."""
    raw = (raw or "").strip()
    if not raw:
        return None
    try:
        return int(raw)
    except ValueError:
        return raw


def channel():
    """Effective force-sub channel (saved value, else the env var), or None."""
    return config.FORCE_SUB_CHANNEL or None


def get_text() -> str:
    return store.get("fsub_text") or ""


def get_button() -> str:
    return store.get("fsub_button") or ""


def normalize_url(url: str) -> str | None:
    """Return a usable link, or None if it is not one."""
    url = url.strip()
    if url.startswith("@") and len(url) > 1:
        return f"https://t.me/{url[1:]}"
    if url.lower().startswith(("http://", "https://", "tg://")):
        return url
    if url.lower().startswith(("t.me/", "telegram.me/")):
        return "https://" + url
    return None


def parse_buttons(raw: str) -> tuple[list[tuple[str, str]], list[str]]:
    """Parse 'NAME | link' lines. Returns (buttons, bad_lines)."""
    buttons: list[tuple[str, str]] = []
    bad: list[str] = []
    for line in (raw or "").splitlines():
        line = line.strip()
        if not line:
            continue
        name, sep, url = line.partition("|")
        name = name.strip()
        url = normalize_url(url) if sep else None
        if not name or not url:
            bad.append(line)
            continue
        buttons.append((name, url))
    return buttons, bad


# ── the check itself ─────────────────────────────────────────────────────

async def is_subscribed(client: Client, user_id: int) -> bool:
    ch = channel()
    if not ch:
        return True
    if user_id in config.ADMIN_IDS:          # admins + sudo users
        return True
    if store.is_timed_premium(user_id):
        return True
    try:
        member = await client.get_chat_member(ch, user_id)
        return member.status not in (ChatMemberStatus.BANNED, ChatMemberStatus.LEFT)
    except UserNotParticipant:
        return False
    except Exception:
        # If the channel/config is misconfigured (bot not admin there, bad
        # channel id, etc.) fail open rather than locking every user out.
        return True


async def _invite_link(client: Client) -> str | None:
    ch = channel()
    if ch:
        try:
            chat = await client.get_chat(ch)
            if chat.username:
                return f"https://t.me/{chat.username}"
            if chat.invite_link:
                return chat.invite_link
            return await client.export_chat_invite_link(ch)   # private channel (bot must be admin)
        except Exception:
            if isinstance(ch, str):
                return f"https://t.me/{ch.lstrip('@')}"
    return config.NEWS_CHANNEL_URL or None


def _force_sub_keyboard(invite_link: str | None) -> InlineKeyboardMarkup:
    rows = []
    if invite_link:
        rows.append([InlineKeyboardButton(BTN_JOIN_CHANNEL, url=invite_link)])
    for name, url in parse_buttons(get_button())[0]:
        rows.append([InlineKeyboardButton(name, url=url)])
    rows.append([InlineKeyboardButton(BTN_JOINED, callback_data="forcesub:check")])
    return InlineKeyboardMarkup(rows)


async def enforce(client: Client, message: Message) -> bool:
    """Returns True if the user may proceed. If not, sends the join prompt
    and returns False — callers should stop processing the message."""
    user = message.from_user
    if not user:
        return True
    if await is_subscribed(client, user.id):
        return True

    invite_link = await _invite_link(client)
    markup = _force_sub_keyboard(invite_link)
    text = get_text() or FORCE_SUB_TEXT
    try:
        await message.reply_text(text, reply_markup=markup, quote=True,
                                 disable_web_page_preview=True)
    except Exception:
        # bad markdown in the custom text -> resend as plain text
        await message.reply_text(text, reply_markup=markup, quote=True,
                                 parse_mode=ParseMode.DISABLED,
                                 disable_web_page_preview=True)
    return False
