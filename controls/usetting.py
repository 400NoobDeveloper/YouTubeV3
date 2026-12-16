"""
plugins/usetting.py — /usersettings panel (also /usersetting): Thumbnails.

Flow
----
  /usersettings (or /start -> Usersetting)  → main panel   (Thumbnails, Back)
  Thumbnails                                → Set Thumbnail / View Thumbnail / Back
  Set Thumbnail                             → the next photo the user sends is saved as thumbnail

Back on the main panel returns to the /start message (callback "start:home", plugins/xsettings.py).
The /botsettings admin panel is in plugins/bsetting.py, everything else is in plugins/xsettings.py.
"""

import json
import logging
import os
from contextlib import suppress

from pyrogram import Client, filters
from pyrogram.errors import MessageNotModified
from pyrogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

from services.database import db
from services import telegram as messages
from services import telegram as panel
from services.telegram import thumbnail_path

log = logging.getLogger("bot")


# user_ids who just tapped "Set Thumbnail" and whose next photo should be saved.
# Persisted to disk (like _awaiting_cookies in plugins/bsetting.py) so a restart between the
# "Set Thumbnail" tap and the photo actually being sent doesn't leave the
# user stuck silently sending a photo that's never picked up.
_AWAITING_THUMBNAIL_STATE_FILE = os.path.join(os.path.dirname(__file__), "..", ".awaiting_thumbnail.json")


def _load_awaiting_thumbnail() -> set[int]:
    try:
        with open(_AWAITING_THUMBNAIL_STATE_FILE, "r", encoding="utf-8") as f:
            return set(json.load(f))
    except Exception:
        return set()


def _save_awaiting_thumbnail() -> None:
    try:
        with open(_AWAITING_THUMBNAIL_STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(list(_awaiting_thumbnail), f)
    except Exception as exc:
        log.warning("Failed to persist awaiting-thumbnail state: %s", exc)


_awaiting_thumbnail: set[int] = _load_awaiting_thumbnail()


# ── /usersettings panel (same style as /botsettings) ─────────────────────────
#
#   /usersettings (or /start -> Usersetting)  → main panel   (Thumbnails, Back)
#   Thumbnails                                → THUMBNAIL    (Set Thumbnail, View Thumbnail, Back)
#
# Back on the main panel returns to the /start message (callback "start:home", plugins/xsettings.py).

# user_id -> (chat_id, message_id) of the Thumbnails panel they last opened, so its
# "Current Value" can be refreshed right after a new thumbnail is saved.
_thumb_panel: dict[int, tuple[int, int]] = {}


def _usersetting_text() -> str:
    return messages.USER_SETTINGS_TEXT


def _usersetting_keyboard() -> InlineKeyboardMarkup:
    """Main panel: one full-width button per row."""
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton(messages.BTN_THUMBNAILS, callback_data="usersetting:thumbnails")],
            [InlineKeyboardButton(messages.BTN_BACK, callback_data="start:home")],
        ]
    )


async def _has_thumbnail(user_id: int) -> bool:
    return os.path.exists(thumbnail_path(user_id)) or bool(await db.get_thumbnail(user_id))


async def _thumbnail_text(user_id: int) -> str:
    current = "Set" if await _has_thumbnail(user_id) else "Not set"
    return messages.THUMBNAIL_PANEL_TEXT.format(current=current)


def _thumbnail_keyboard() -> InlineKeyboardMarkup:
    """Thumbnails screen: Set Thumbnail / View Thumbnail / Back, one per row."""
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton(messages.BTN_SET_THUMBNAIL, callback_data="usersetting:set_thumb")],
            [InlineKeyboardButton(messages.BTN_VIEW_THUMBNAIL, callback_data="usersetting:view_thumb")],
            [InlineKeyboardButton(messages.BTN_BACK, callback_data="usersetting:main")],
        ]
    )


@Client.on_message(filters.command(["usersetting", "usersettings"]) & filters.private)
async def usersetting_cmd(client: Client, message: Message):
    await panel.show(client, message, _usersetting_text(), _usersetting_keyboard())


@Client.on_callback_query(filters.regex(r"^usersetting:main$"))
async def usersetting_main_cb(client: Client, query: CallbackQuery):
    """Back from the Thumbnails screen -> main User Settings panel."""
    with suppress(MessageNotModified):
        await query.message.edit_text(_usersetting_text(), reply_markup=_usersetting_keyboard())
    await query.answer()


@Client.on_callback_query(filters.regex(r"^usersetting:thumbnails$"))
async def thumbnails_cb(client: Client, query: CallbackQuery):
    user_id = query.from_user.id
    _thumb_panel[user_id] = (query.message.chat.id, query.message.id)
    with suppress(MessageNotModified):
        await query.message.edit_text(
            await _thumbnail_text(user_id),
            reply_markup=_thumbnail_keyboard(),
        )
    await query.answer()


@Client.on_callback_query(filters.regex(r"^usersetting:set_thumb$"))
async def set_thumb_cb(client: Client, query: CallbackQuery):
    _awaiting_thumbnail.add(query.from_user.id)
    _save_awaiting_thumbnail()
    _thumb_panel[query.from_user.id] = (query.message.chat.id, query.message.id)
    await query.answer()
    await query.message.reply_text(messages.SEND_THUMBNAIL_PROMPT, quote=True)


@Client.on_callback_query(filters.regex(r"^usersetting:view_thumb$"))
async def view_thumb_cb(client: Client, query: CallbackQuery):
    await query.answer()
    user_id = query.from_user.id
    path = thumbnail_path(user_id)

    if os.path.exists(path):
        await client.send_photo(query.message.chat.id, path, caption=messages.CURRENT_THUMBNAIL)
        return

    file_id = await db.get_thumbnail(user_id)
    if file_id:
        await client.send_photo(query.message.chat.id, file_id, caption=messages.CURRENT_THUMBNAIL)
        try:
            await client.download_media(file_id, file_name=path)
        except Exception:
            pass
        return

    await query.message.reply_text(messages.NO_THUMBNAIL, quote=True)


@Client.on_message(filters.photo & filters.private)
async def receive_thumbnail(client: Client, message: Message):
    if message.from_user.id not in _awaiting_thumbnail:
        return
    _awaiting_thumbnail.discard(message.from_user.id)
    _save_awaiting_thumbnail()

    path = thumbnail_path(message.from_user.id)
    await client.download_media(message, file_name=path)
    await db.set_thumbnail(message.from_user.id, message.photo.file_id)
    await message.reply_text(messages.THUMBNAIL_SAVED, quote=True)

    # refresh "Current Value" on the Thumbnails panel the user came from (if it is still there)
    panel = _thumb_panel.get(message.from_user.id)
    if panel:
        with suppress(Exception):
            await client.edit_message_text(
                panel[0], panel[1],
                await _thumbnail_text(message.from_user.id),
                reply_markup=_thumbnail_keyboard(),
            )
