"""
plugins/xsettings.py — every command and handler that is not /botsettings or /usersettings.

  /start, /help, /privacy      start screen (+ the Usersetting button and its Back), help, privacy,
                               the Force Sub "check" button
  /stats, /broadcast           admin commands (ADMIN_IDS only)
  any other /command           removed from the chat

/botsettings (with the maintenance gate and the cookies upload) is in plugins/bsetting.py,
/usersettings is in plugins/usetting.py.
"""

import asyncio
import logging
import os
from contextlib import suppress

from pyrogram import Client, filters
from pyrogram.errors import MessageNotModified, RPCError
from pyrogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

from services import telegram as messages
from services import telegram as panel
from services import variables as config
from services.database import db
from services.telegram import enforce, is_subscribed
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
    from handlers.youtube import ACTIVE as _running      # users with a download running right now
    queue = len(_running)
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
