"""
plugins/bsetting.py — /botsettings admin panel (also /botsetting, /bsetting, /bsettings).

Flow
----
  /botsettings          → main panel   (Set Channel, Set Variables, Maintenance, Close)
  Set Channel           → Log Channel / Force Sub / News Channel / Back
  Set Variables         → Cookies / Sudo / Premium User / Back
  Log / News Channel    → Variable + Description + Current Value  (SET / RESET / BACK)
  Force Sub             → same, plus CUSTOM MESSAGE / CUSTOM BUTTON
  Cookies               → Upload File / Paste Base64 / Back  (handlers at the bottom of this file)
  Sudo                  → sudo users: permanent, full admin access (SET / RESET / BACK)
  Premium User          → timed premium users: skip Force Sub + work during maintenance
                          (SET "ID 7d" / REMOVE / BACK)
  Maintenance           → True / Back  (True = bot under maintenance)

Saved values live in helpers/settings_store.py and are applied on top of config.py, so
the rest of the bot (force sub, log channel, /start news link, admin checks) picks them up.
The Force Sub check itself is in helpers/force_sub.py.

Also in this file
-----------------
  * the maintenance gate (runs before every other handler, group -3)
  * the cookies upload handlers (document / pasted COOKIES_B64) and the /cancel command for them
  * admin_filter (ADMIN_IDS only), reused by plugins/xsettings.py for /stats and /broadcast

Force-sub settings
------------------
  force_sub     saved from /botsettings → Set Channel → Force Sub
                (FORCE_SUB_CHANNEL from the environment is used when nothing is saved)
  fsub_text     saved from … → Force Sub → Custom Message
  fsub_button   saved from … → Force Sub → Custom Button  ("NAME | link", one per line)
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import json
import logging
import os
import re
import time
from contextlib import suppress

import aiohttp
from pyrogram import Client, StopPropagation, filters
from pyrogram.enums import ParseMode
from pyrogram.errors import MessageNotModified
from pyrogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

from services import variables as config
from services import database as cookies_store
from services import database as store
from services import telegram as messages
from services import telegram as panel
from services.database import DEFAULT_NEWS_CHANNEL, is_staff
from services.telegram import channel, int_or_str, parse_buttons
from services.telegram import sc as _sc

log = logging.getLogger("bot")


# ── permission checks (admins from ADMIN_IDS + sudo users) ───────────────────

def is_admin(_, __, message: Message) -> bool:
    """ADMIN_IDS only (sudo users are not included). Used for the cookies upload and,
    through plugins/xsettings.py, for /stats and /broadcast."""
    return bool(message.from_user) and message.from_user.id in config.ADMIN_IDS


admin_filter = filters.create(is_admin)


async def _require_message(client: Client, message: Message) -> bool:
    if message.from_user and is_staff(message.from_user.id):
        return True
    await panel.show(client, message, messages.NOT_ADMIN, panel.back_keyboard())
    return False


async def _require_callback(query: CallbackQuery) -> bool:
    if query.from_user and is_staff(query.from_user.id):
        return True
    await query.answer(messages.NOT_ADMIN, show_alert=True)
    return False


async def _bot_api_send(chat_id, text: str) -> None:
    """Post through the Bot API over HTTP (same way helpers/log_channel.py does), so the
    check does not depend on Pyrogram resolving the channel. Raises on failure."""
    url = f"https://api.telegram.org/bot{config.BOT_TOKEN}/sendMessage"
    async with aiohttp.ClientSession() as http:
        async with http.post(url, json={"chat_id": chat_id, "text": text},
                             timeout=aiohttp.ClientTimeout(total=30)) as resp:
            data = await resp.json()
    if not data.get("ok"):
        raise RuntimeError(data.get("description") or "Bot API error")


# ═════════════════════════════════════════════════════════════════════════════
#  /botsettings panel
# ═════════════════════════════════════════════════════════════════════════════


# user_id -> setting key they're currently typing a value for
_pending: dict[int, str] = {}
# user_id -> (chat_id, message_id, reply_to_message_id) of the Set prompt they are answering
_prompt: dict[int, tuple[int, int, int | None]] = {}

# Settings handled by the bset: callbacks (SET / RESET / BACK screens)
_LABELS: dict[str, str] = {
    "log_channel":  "Log Channel",
    "news_channel": "News Channel",
    "sudo":         "Sudo Users",
}

# Variable name + description shown on the detail screen of the channel settings.
# Some texts have their line breaks written out ("\n") on purpose: Telegram makes a bubble
# a few pixels wider when its longest line is a paragraph of its own than when the same
# line comes from automatic wrapping, and this keeps all these screens the same width.
_VARS: dict[str, dict] = {
    "log_channel":  {"var": "LOG_CHANNEL",
                     "desc": "Channel where the bot sends its logs."},
    "news_channel": {"var": "NEWS_CHANNEL",
                     "desc": "Channel linked in\nthe /start message so users can\nfollow the latest updates."},
}

# True/False variables (only Maintenance here). Their detail screen shows the variable name,
# description, current value and a True / False toggle + Back.
_BOOL_VARS: dict[str, dict] = {
    "maintenance": {
        "var":     "MAINTENANCE_MODE",
        "desc":    """When True the bot is under maintenance: only admins (ADMIN_IDS), sudo and premium users can use it, """
                   """normal users only get "This bot is under maintenance." Default: False.""",
        "default": False,
    },
}

# Hint shown in the Set-value prompt for each key
_HINTS: dict[str, str] = {
    "log_channel":  "Send the numeric channel ID (e.g. -1001234567890) or username (@mychannel). Send `none` to clear.",
    "news_channel": "Send the channel username (@mychannel) or invite link. Send `none` to go back to the default (" + DEFAULT_NEWS_CHANNEL + ").",
    "sudo":         (
        # Line breaks written out on purpose: "user ID to make that user SUDO" is a paragraph of its
        # own about as wide as the Log Channel screen's longest line, so this bubble gets the same
        # full width as that screen.
        "Send a numeric Telegram\n"
        "user ID to make that user SUDO\n"
        "(permanent, full access to\n"
        "every command, including /botsettings).\n"
        "For timed access to /settings and the premium features use Premium User instead.\n"
        "Send `remove <user_id>` to revoke.\n\n"
        "Example: `123456789` or `remove 123456789`"
    ),
}

# Force Sub screens (handled by the fsub: callbacks): key -> (label, hint)
_FSUB_ITEMS: dict[str, tuple[str, str]] = {
    "force_sub": (
        "Force Sub",
        "Send the numeric channel ID (e.g. -1001234567890) or username (@mychannel). "
        "The bot must be an admin of that channel.\n"
        "Send `none` to clear.",
    ),
    "fsub_text": (
        "Custom Message",
        "Send the message users will see when they have not joined the Force Sub channel.\n"
        "Send `none` to go back to the default message.",
    ),
    "fsub_button": (
        "Custom Button",
        "Send the button as  NAME | link  (one button per line).\n\n"
        "Example:\nDISCUSS | https://t.me/shinchan_discuss\n\n"
        "Send `none` to remove it.",
    ),
}

def _btn(label: str, data: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(_sc(label), callback_data=data)


# ── Helpers ───────────────────────────────────────────────────────────────────

def _fmt(value) -> str:
    if value is None or value == "":
        return "not set"
    return str(value)


def _bool_value(key: str) -> bool:
    return store.get_maintenance()


def _bool_detail_text(key: str) -> str:
    """Variable / Description / Current Value screen for a True/False variable."""
    v = _BOOL_VARS[key]
    return (
        f"Variable: {v['var']}\n\n"
        f"Description: {v['desc']}\n\n"
        f"Current Value: {_bool_value(key)}\n\n"
        "Choose a valid value for the above Var"
    )


def _bool_keyboard(key: str) -> InlineKeyboardMarkup:
    # one toggle button that shows the value a tap will set (False while it is True,
    # True while it is False), then Back
    turn_on = not _bool_value(key)
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(str(turn_on), callback_data=f"bset:setbool:{key}:{int(turn_on)}")],
        [InlineKeyboardButton("ʙᴀᴄᴋ", callback_data="bset:back")],
    ])


def _on_off(flag: bool) -> str:
    return "ON" if flag else "OFF"


def _set_or_not(value) -> str:
    return "SET" if value else "NOT SET"


def _settings_text() -> str:
    """Main panel text (same style as the Set Channel screen)."""
    return (
        "Variable: BOT_SETTINGS\n\n"
        "Description: Manage the channels, variables (cookies, sudo and premium users) "
        "and maintenance mode of this bot from one place.\n\n"
        "Tap a button below to configure\n"
        "a setting."
    )


def _settings_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [_btn("ꜱᴇᴛ ᴄʜᴀɴɴᴇʟ",   "bset:setch")],
        [_btn("ꜱᴇᴛ ᴠᴀʀɪᴀʙʟᴇꜱ", "bset:setvar")],
        [_btn(f"ᴍᴀɪɴᴛᴇɴᴀɴᴄᴇ: {_on_off(store.get_maintenance())}", "bset:boolview:maintenance")],
        [_btn("ᴄʟᴏꜱᴇ",         "bset:close")],
    ])


# ── Set Variables screen: String Session / Sudo / Premium User / Private Links ──

_SET_VARIABLES_TEXT = (
    "Variable: SET_VARIABLES\n\n"
    "Description: Manage the cookies, sudo users and premium users of this bot.\n\n"
    "Choose the variable you want to set."
)


def _vars_text() -> str:
    return _SET_VARIABLES_TEXT


def _vars_keyboard() -> InlineKeyboardMarkup:
    """One full-width button per variable, each showing its current value."""
    return InlineKeyboardMarkup([
        [_btn(f"ᴄᴏᴏᴋɪᴇꜱ: {_set_or_not(os.path.exists(config.COOKIES_FILE))}", "bset:cookies")],
        [_btn(f"ꜱᴜᴅᴏ: {len(store.get_sudo_users())}",                         "bset:view:sudo")],
        [_btn(f"ᴘʀᴇᴍɪᴜᴍ ᴜꜱᴇʀ: {len(store.get_timed_premium())}",              "bset:pview")],
        [_btn("ʙᴀᴄᴋ",                                                          "bset:back")],
    ])


# ── Cookies screen (the Upload File / Paste Base64 buttons are handled at the bottom of this file) ──

def _cookies_text() -> str:
    return (
        "Variable: COOKIES_FILE\n\n"
        "Description: cookies.txt (Netscape format) that yt-dlp uses for age-restricted "
        "and member-only videos.\n\n"
        f"Current Value: {_set_or_not(os.path.exists(config.COOKIES_FILE)).lower()}\n\n"
        "Choose how you want to upload the cookies."
    )


def _cookies_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [_btn("ᴜᴘʟᴏᴀᴅ ꜰɪʟᴇ",  "botsetting:set_cookies_file")],
        [_btn("ᴘᴀꜱᴛᴇ ʙᴀꜱᴇ64", "botsetting:set_cookies_b64")],
        [_btn("ʙᴀᴄᴋ",         "bset:setvar")],
    ])


_SET_CHANNEL_TEXT = (
    "Variable: SET_CHANNEL\n\n"
    "Description: Manage the log channel, force sub channel and news channel used by this bot.\n\n"
    "Choose the channel you want to set."
)


def _set_channel_keyboard() -> InlineKeyboardMarkup:
    """Log Channel / Force Sub / News Channel / Back."""
    return InlineKeyboardMarkup([
        [_btn(f"ʟᴏɢ ᴄʜᴀɴɴᴇʟ: {_set_or_not(config.LOG_CHANNEL)}",                    "bset:view:log_channel")],
        [_btn(f"ꜰᴏʀᴄᴇ ꜱᴜʙ: {_set_or_not(channel())}",                               "fsub:menu")],
        [_btn(f"ɴᴇᴡꜱ ᴄʜᴀɴɴᴇʟ: {'DEFAULT' if store.get('news_channel') == DEFAULT_NEWS_CHANNEL else 'CUSTOM'}", "bset:view:news_channel")],
        [_btn("ʙᴀᴄᴋ",                                                               "bset:back")],
    ])


def _back_target(key: str) -> str:
    """Log / News channel screens go back to Set Channel; Session / Sudo go to Set Variables."""
    return "bset:setch" if key in ("log_channel", "news_channel") else "bset:setvar"


def _current_value(key: str) -> str:
    """Value shown on a detail screen (the effective one: saved value, else the env var)."""
    if key == "log_channel":
        return _fmt(config.LOG_CHANNEL)
    if key == "news_channel":
        return _fmt(config.NEWS_CHANNEL_URL)
    return _fmt(store.get(key))


def _detail_text(key: str) -> str:
    """Text of the SET / RESET / BACK screen (log channel, news channel, sudo)."""
    if key in _VARS:
        v = _VARS[key]
        return (
            f"Variable: {v['var']}\n\n"
            f"Description: {v['desc']}\n\n"
            f"Current Value: {_current_value(key)}\n\n"
            + v.get("last", "Choose the channel you want to\nset for the above Var.")
        )
    # Sudo Users: same Variable / Description / Current Value / closing line layout as the other
    # screens. The closing line is split after "configure" (a paragraph of its own, as wide as the
    # Log Channel screen's "Choose the channel you want to" line) so the bubble gets the same width.
    sudo_users = store.get_sudo_users()
    current = (
        "\n" + "\n".join(f"• `{uid}`" for uid in sudo_users)
        if sudo_users else " none"
    )
    return (
        "Variable: SUDO_USERS\n\n"
        "Description: Users with permanent, full admin access to every command of this bot "
        "(including /botsettings). Admins from ADMIN_IDS always keep access.\n\n"
        f"Current Value:{current}\n\n"
        "Tap a button below to configure\n"
        "a setting."
    )


def _log_set_text() -> str:
    """Log Channel 'Set' prompt: same layout/size as the detail screen
    (Variable / Description / Current Value / one closing instruction)."""
    v = _VARS["log_channel"]
    return (
        f"Variable: {v['var']}\n\n"
        f"Description: {v['desc']}\n\n"
        f"Current Value: {_current_value('log_channel')}\n\n"
        "Send the channel ID (e.g. -1001234567890) or @username."
    )


def _news_set_text() -> str:
    """News Channel 'Set' prompt: same layout as the Log Channel one
    (Variable / Description / Current Value / closing line).

    Telegram balances the lines of a wrapped paragraph, so a long paragraph ends up
    narrower than the bubble limit. The bubble only gets full width when some line is
    a short paragraph of its own that is almost as wide as the limit - on the Log Channel
    screen that is the Current Value line. Here it is the first line of the closing
    instruction ("Choose the channel you want to"), put on its own line on purpose."""
    v = _VARS["news_channel"]
    return (
        f"Variable: {v['var']}\n\n"
        f"Description: {v['desc']}\n\n"
        f"Current Value: {_current_value('news_channel')}\n\n"
        "Choose the channel you want to\n"
        "set for the above Var."
    )


def _detail_keyboard(key: str) -> InlineKeyboardMarkup:
    """SET / RESET / BACK buttons shown after tapping a setting."""
    return InlineKeyboardMarkup([
        [_btn("ꜱᴇᴛ",   f"bset:set:{key}")],
        [_btn("ʀᴇꜱᴇᴛ", f"bset:reset:{key}")],
        [_btn("ʙᴀᴄᴋ",  _back_target(key))],
    ])


def _input_keyboard(key: str) -> InlineKeyboardMarkup:
    """Shown while waiting for the admin to type a new value."""
    return InlineKeyboardMarkup([[_btn("ʙᴀᴄᴋ", _back_target(key))]])


# ── Premium User screens (timed premium) ─────────────────────────────────────

_PREMIUM_SET_HINT = (
    "Send the user ID and the time, separated by a space.\n\n"
    "Example: `7266587416 7d`\n\n"
    "Time units: m = minutes, h = hours, d = days, w = weeks, mo = months, y = years."
)
_PREMIUM_REMOVE_HINT = (
    "Send the user ID to remove premium from.\n\n"
    "Example: `7266587416`"
)

_UNIT_SECONDS = {
    "s": 1, "m": 60, "h": 3600, "d": 86400, "w": 7 * 86400,
    "mo": 30 * 86400, "y": 365 * 86400,
}


def _parse_duration(raw: str) -> int | None:
    """'7d' -> 604800 seconds, '12h', '30m', '2w', '1mo', '1y'. None if invalid."""
    m = re.fullmatch(r"(\d+)\s*(s|m|h|d|w|mo|y)", raw.strip().lower())
    if not m:
        return None
    seconds = int(m.group(1)) * _UNIT_SECONDS[m.group(2)]
    return seconds if 0 < seconds <= 20 * 365 * 86400 else None


def _left(end: float) -> str:
    """Time remaining as '6d 23h', '5h 10m' or '12m'."""
    secs = max(0, int(end - time.time()))
    d, rem = divmod(secs, 86400)
    h, rem = divmod(rem, 3600)
    m = rem // 60
    if d:
        return f"{d}d {h}h"
    if h:
        return f"{h}h {m}m"
    return f"{max(m, 1)}m"


def _premium_text() -> str:
    users = store.get_timed_premium()
    current = (
        "\n".join(f"• `{uid}` - {_left(end)} left"
                  for uid, end in sorted(users.items(), key=lambda kv: kv[1]))
        if users else "none"
    )
    return (
        "Variable: PREMIUM_USER\n\n"
        "Description: Users with temporary Premium access: they skip the Force Sub check "
        "and can still use the bot while maintenance mode is on. It ends automatically "
        "when the time is over. (Sudo users have full access and never expire.)\n\n"
        f"Current Value:\n{current}\n\n"
        "Choose an action below."
    )


def _premium_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [_btn("ꜱᴇᴛ",    "bset:pset")],
        [_btn("ʀᴇᴍᴏᴠᴇ", "bset:prem")],
        [_btn("ʙᴀᴄᴋ",   "bset:setvar")],
    ])


def _premium_input_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[_btn("ʙᴀᴄᴋ", "bset:pview")]])


async def _input_premium(message: Message, key: str, value: str) -> None:
    """Admin typed 'USER_ID 7d' (premium_set) or 'USER_ID' (premium_remove)."""
    user_id = message.from_user.id
    parts = value.split()

    if key == "premium_set":
        target = int(parts[0]) if len(parts) == 2 and parts[0].isdigit() else None
        seconds = _parse_duration(parts[1]) if len(parts) == 2 else None
        if target is None or seconds is None:
            await message.reply_text(
                "Invalid format. Send the user ID and the time, like:\n`7266587416 7d`",
                reply_markup=_premium_input_keyboard(), quote=True,
            )
            return                                  # stay in "waiting for value" mode
        end = store.set_timed_premium(target, seconds)
        result = f"User `{target}` is now premium for {_left(end)}."
    else:
        if len(parts) != 1 or not parts[0].isdigit():
            await message.reply_text(
                "Invalid user ID. Send a numeric Telegram user ID.",
                reply_markup=_premium_input_keyboard(), quote=True,
            )
            return
        target = int(parts[0])
        removed = store.remove_timed_premium(target)
        result = (f"Premium removed from user `{target}`." if removed
                  else f"User `{target}` has no active premium.")

    _pending.pop(user_id, None)
    await message.reply_text(
        result + "\n\n" + _premium_text(),
        reply_markup=_premium_keyboard(), quote=True,
    )


# ── Force Sub screens ─────────────────────────────────────────────────────────

def _fsub_menu_text() -> str:
    return (
        "Variable: FORCE_SUB\n\n"
        "Description: Channel users must join before they can use the bot.\n\n"
        "Choose the channel you want to set for the above Var."
    )


def _fsub_menu_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [_btn("ᴄᴜꜱᴛᴏᴍ ᴍᴇꜱꜱᴀɢᴇ", "fsub:view:fsub_text")],
        [_btn("ᴄᴜꜱᴛᴏᴍ ʙᴜᴛᴛᴏɴ",  "fsub:view:fsub_button")],
        [_btn("ʙᴀᴄᴋ",           "bset:setch")],
    ])


# Variable name + description shown on the Custom Message / Custom Button screens
_FSUB_ITEM_INFO: dict[str, tuple[str, str]] = {
    # Both descriptions start with the same words as the FORCE_SUB screen ("Channel users must
    # join ...") so the first line wraps exactly like it does there and the bubble gets the
    # same width.
    "fsub_text": (
        "FORCE_SUB_TEXT",
        "Channel users must join the Force Sub channel to use the bot. Until they do, "
        "they see this message. When it is not set, the default message is used.",
    ),
    "fsub_button": (
        "FORCE_SUB_BUTTON",
        "Channel users must join the Force Sub channel to use the bot. This button is "
        "shown below the message they see, written as NAME | link (one per line).",
    ),
}


def _fsub_item_text(key: str) -> str:
    var, desc = _FSUB_ITEM_INFO[key]
    return (
        f"Variable: {var}\n\n"
        f"Description: {desc}\n\n"
        f"Current Value: {_fmt(store.get(key))}\n\n"
        "Tap a button below to configure a setting."
    )


def _fsub_set_text(key: str) -> str:
    """Screen shown after SET on Custom Message / Custom Button: Variable, Description,
    Current Value, then what to send (same layout as the Log Channel set screen)."""
    label, hint = _FSUB_ITEMS[key]
    if key not in _FSUB_ITEM_INFO:
        return f"Set {label}\n\n{hint}"
    var, desc = _FSUB_ITEM_INFO[key]
    return (
        f"Variable: {var}\n\n"
        f"Description: {desc}\n\n"
        f"Current Value: {_fmt(store.get(key))}\n\n"
        f"{hint}"
    )


def _fsub_staged_text(key: str, value: str, verified: bool) -> str:
    """Typed Custom Message / Custom Button waiting for the Verify / Update taps."""
    var, desc = _FSUB_ITEM_INFO[key]
    if not value:
        shown = "none (clear)"
    else:
        shown = value if len(value) <= 800 else value[:800] + "…"
    return (
        f"Variable: {var}\n\n"
        f"Description: {desc}\n\n"
        f"New Value: {shown}\n\n"
        + ("Tap Update to save it." if verified else "Tap Verify to check it.")
    )


def _fsub_staged_keyboard(key: str, verified: bool) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [_btn("ᴜᴘᴅᴀᴛᴇ", f"fsub:update:{key}") if verified else _btn("ᴠᴇʀɪꜰʏ", f"fsub:verify:{key}")],
        [_btn("ʙᴀᴄᴋ",   f"fsub:view:{key}")],
    ])


def _fsub_problem(key: str, value: str) -> str | None:
    """The Verify check. Returns the problem text, or None when the value is fine."""
    if not value:
        return None
    if key == "fsub_button":
        buttons, bad = parse_buttons(value)
        if bad or not buttons:
            return "⚠️ Invalid button format. Use  NAME | link  (one per line)."
    elif key == "fsub_text" and len(value) > 3500:
        return "⚠️ The message is too long. Keep it under 3500 characters."
    return None


async def _show_in_prompt(client: Client, chat_id: int, prompt, text: str,
                          markup: InlineKeyboardMarkup) -> None:
    """Edit the Set prompt message in place (no new page). Sends a fresh one only if it is gone."""
    if prompt:
        try:
            await client.edit_message_text(
                prompt[0], prompt[1], text,
                reply_markup=markup, parse_mode=ParseMode.DISABLED,
            )
            return
        except MessageNotModified:
            return
        except Exception:
            pass
    await client.send_message(chat_id, text, reply_markup=markup, parse_mode=ParseMode.DISABLED)


def _fsub_item_keyboard(key: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [_btn("ꜱᴇᴛ",   f"fsub:set:{key}")],
        [_btn("ʀᴇꜱᴇᴛ", f"fsub:reset:{key}")],
        [_btn("ʙᴀᴄᴋ",  "fsub:menu")],
    ])


def _fsub_input_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[_btn("ʙᴀᴄᴋ", "fsub:menu")]])


async def _fsub_edit(query: CallbackQuery, text: str, markup: InlineKeyboardMarkup,
                     md: bool = False) -> None:
    """md=True renders the italic hint line; the custom message / button screens stay
    plain because they show the admin's own text."""
    try:
        await query.message.edit_text(
            text, reply_markup=markup,
            parse_mode=ParseMode.DEFAULT if md else ParseMode.DISABLED,
        )
    except MessageNotModified:
        pass


# ── Text input (admin types a new value) ──────────────────────────────────────

def _is_pending(_, __, message: Message) -> bool:
    return bool(message.from_user and message.from_user.id in _pending)


async def _input_sudo(message: Message, value: str) -> None:
    if value.lower().startswith("remove "):
        try:
            target_id = int(value.split(None, 1)[1].strip())
            removed = store.remove_sudo_user(target_id)
            reply = (
                f"User `{target_id}` removed from sudo.\n\n"
                if removed else
                f"User `{target_id}` was not in the sudo list.\n\n"
            ) + _vars_text()
        except (ValueError, IndexError):
            reply = "Invalid format. Use `remove <user_id>`.\n\n" + _vars_text()
    else:
        try:
            target_id = int(value)
            store.add_sudo_user(target_id)
            reply = f"User `{target_id}` is now a sudo user.\n\n" + _vars_text()
        except ValueError:
            reply = "Invalid user ID. Send a numeric Telegram user ID.\n\n" + _vars_text()
    await message.reply_text(reply, reply_markup=_vars_keyboard(), quote=True)


# user_id -> (key, parsed value, verified): a typed Log / News channel value waiting for the Verify / Update taps
_staged: dict[int, tuple[str, object, bool]] = {}


def _parse_channel_value(key: str, value: str):
    """Typed text -> value to store (None = clear)."""
    if key == "log_channel":
        if value.lower() in ("none", "off", "disable", "disabled", "0", ""):
            return None
        try:
            return int(value)
        except ValueError:
            return value                     # keep as username string
    if value.lower() in ("none", "off", "disable", "disabled", ""):
        return None
    return value


def _confirm_text(key: str, value, verified: bool) -> str:
    v = _VARS[key]
    shown = "none (clear)" if value is None else f"`{value}`"
    closing = "Tap Update to save it." if verified else "Tap Verify to check it."
    return (
        f"Variable: {v['var']}\n\n"
        f"Description: {v['desc']}\n\n"
        f"New Value: {shown}\n\n"
        + closing
    )


def _confirm_keyboard(key: str, verified: bool) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [_btn("ᴜᴘᴅᴀᴛᴇ", f"bset:update:{key}") if verified else _btn("ᴠᴇʀɪꜰʏ", f"bset:verify:{key}")],
        [_btn("ʙᴀᴄᴋ",   f"bset:view:{key}")],
    ])


async def _send_screen(client: Client, chat_id: int, reply_to: int | None,
                       text: str, markup: InlineKeyboardMarkup) -> None:
    """Send the screen as a new message, quoting the original /botsettings command
    (same look as the first screen). Falls back to a plain message."""
    if reply_to:
        try:
            orig = await client.get_messages(chat_id, reply_to)
            if orig and not getattr(orig, "empty", False):
                await orig.reply_text(text, reply_markup=markup, quote=True)
                return
        except Exception:
            pass
    await client.send_message(chat_id, text, reply_markup=markup)


async def _input_channel(client: Client, message: Message, key: str, value: str) -> None:
    """Log channel / News channel: the admin typed the value.

    The typed message is deleted and the Set prompt is edited (same message) into a
    Variable / Description / New Value screen. Tap Verify (top toast "Verified.", Log
    Channel only), then Update (saves, top toast "<Label> updated."). A top toast needs
    a button tap, so each step is its own button - see botsettings_callback.
    """
    user_id  = message.from_user.id
    chat_id  = message.chat.id
    prompt   = _prompt.pop(user_id, None)
    parsed   = _parse_channel_value(key, value)
    # only a Log Channel value needs the Verify step; a cleared value or the News Channel go straight to Update
    verified = not (key == "log_channel" and parsed)
    _staged[user_id] = (key, parsed, verified)

    with suppress(Exception):
        await message.delete()                      # the value the admin typed

    text, markup = _confirm_text(key, parsed, verified), _confirm_keyboard(key, verified)
    if prompt:
        try:
            await client.edit_message_text(prompt[0], prompt[1], text, reply_markup=markup)
            return
        except MessageNotModified:
            return
        except Exception:
            pass                                    # prompt is gone -> send a fresh screen
    await _send_screen(client, chat_id, prompt[2] if prompt else None, text, markup)


async def _input_fsub_item(client: Client, message: Message, key: str, value: str) -> None:
    """Custom Message / Custom Button: the admin typed the value.

    The typed message is deleted, the Set prompt turns (same message) into the
    Variable / Description / New Value screen, and Verify -> Update do the rest
    (see the fsub: callback; each tap shows a top toast)."""
    user_id = message.from_user.id
    chat_id = message.chat.id
    prompt  = _prompt.get(user_id)

    with suppress(Exception):
        await message.delete()                          # the value the admin typed

    if value.lower() in ("none", "off", "disable", "disabled", ""):
        value = ""
    elif key == "fsub_text":
        # keep bold / italic / links the admin applied in Telegram
        value = message.text.markdown.strip() if message.entities else value
    else:  # fsub_button
        buttons, bad = parse_buttons(value)
        if bad or not buttons:
            await _show_in_prompt(
                client, chat_id, prompt,
                "⚠️ Invalid button format. Use  NAME | link  (one per line).\n\n" + _fsub_set_text(key),
                _fsub_input_keyboard(),
            )
            return                                      # stay in "waiting for value" mode
        value = "\n".join(f"{n} | {u}" for n, u in buttons)

    _pending.pop(user_id, None)
    _prompt.pop(user_id, None)
    verified = not value                                # clearing needs no check
    _staged[user_id] = (key, value, verified)
    await _show_in_prompt(
        client, chat_id, prompt,
        _fsub_staged_text(key, value, verified), _fsub_staged_keyboard(key, verified),
    )


async def _input_fsub(client: Client, message: Message, key: str, value: str) -> None:
    """Force Sub channel / Custom Message / Custom Button."""
    if key in _FSUB_ITEM_INFO:
        await _input_fsub_item(client, message, key, value)
        return
    user_id = message.from_user.id
    label = _FSUB_ITEMS[key][0]

    if value.lower() in ("none", "off", "disable", "disabled", ""):
        value = ""
    elif key == "force_sub":
        value = int_or_str(value)
    elif key == "fsub_text":
        # keep bold / italic / links the admin applied in Telegram
        value = message.text.markdown.strip() if message.entities else value
    else:  # fsub_button
        buttons, bad = parse_buttons(value)
        if bad or not buttons:
            await message.reply_text(
                "Invalid button format. Use  NAME | link  (one per line).\n\n"
                "Example:\nDISCUSS | https://t.me/shinchan_discuss",
                reply_markup=_fsub_input_keyboard(),
                quote=True,
                parse_mode=ParseMode.DISABLED,
            )
            return                      # stay in "waiting for value" mode
        value = "\n".join(f"{n} | {u}" for n, u in buttons)

    _pending.pop(user_id, None)
    store.set(key, value)

    # the bot has to be an admin of the channel, otherwise the join check can't run
    check = ""
    if key == "force_sub" and value:
        try:
            await client.get_chat(value)
        except Exception as e:
            check = (f"⚠️ Saved, but the bot could not open that channel: {type(e).__name__}.\n"
                     "Add the bot to the channel as an admin.\n\n")

    await message.reply_text(
        f"{label} updated.\n\n" + check + _fsub_menu_text(),
        reply_markup=_fsub_menu_keyboard(),
        quote=True,
    )


# ── Registration ──────────────────────────────────────────────────────────────

def can_use_in_maintenance(user_id: int) -> bool:
    """Admins (ADMIN_IDS), sudo users and premium users keep full access while MAINTENANCE_MODE is True;
    only normal (free) users are blocked. Premium = timed premium, expiry is checked on every call.
    Strict on purpose: with ADMIN_IDS unset nobody is exempt (see the guard in the True button)."""
    return is_staff(user_id) or store.is_timed_premium(user_id)


MAINTENANCE_TEXT = "This bot is under maintenance."

# While maintenance is on, a blocked user's message / command is deleted at once and the notice
# "This bot is under maintenance." is shown at the top of their chat. Telegram gives a bot only one way to
# put text in that top bar for a typed command: pin the message. So the notice is pinned silently, and
# after _NOTICE_SECONDS it is unpinned AND deleted again - nothing stays pinned. Another command inside
# that time keeps the same notice up a little longer.
# Set the environment variable MAINTENANCE_PIN=0 to skip the pin (the notice is then a plain chat message
# that is deleted after the same few seconds).
_NOTICE_SECONDS = 3.0
_PIN_NOTICE = os.environ.get("MAINTENANCE_PIN", "1").strip().lower() not in ("0", "false", "no", "off")
_maint_notices: dict[int, dict] = {}     # active: user_id -> {"id": notice message id (0 = still sending), "task": timer, "pinned": bool}

# Notice ids saved in settings ("maintenance_notices") while a notice is up. If the bot is restarted or
# crashes inside those few seconds, the leftover notice (also ones an older version pinned for good) is
# removed the next time that user writes to the bot.
_stored_notices: dict[int, int] = {}


def _load_stored_notices() -> None:
    try:
        for uid, val in (store.get("maintenance_notices") or {}).items():
            _stored_notices[int(uid)] = int(val[0] if isinstance(val, (list, tuple)) else val)
    except Exception as e:
        print(f"[WARN] could not load saved maintenance notices: {e}", flush=True)


def _persist_notices() -> None:
    with suppress(Exception):
        store.set("maintenance_notices", {str(u): [m, 0] for u, m in _stored_notices.items()})


async def _drop_stored_notice(client: Client, user_id: int) -> None:
    """Remove a notice that was left behind (restart / older version): unpin if needed, then delete."""
    msg_id = _stored_notices.pop(user_id, None)
    if msg_id:
        await _remove_notice(client, user_id, msg_id, pinned=True)
    _persist_notices()


def _maintenance_blocks(user_id: int) -> bool | None:
    """True = maintenance is on and this user is not allowed through, False = let them through,
    None = could not tell (storage error): treat as "let through"."""
    try:
        return store.get_maintenance() and not can_use_in_maintenance(user_id)
    except Exception as e:                           # never let a storage hiccup crash the gate
        print(f"[WARN] maintenance check failed: {e}", flush=True)
        return None


async def _remove_notice(client: Client, user_id: int, msg_id: int, pinned: bool = False) -> None:
    """Unpin (if it was pinned) and delete a maintenance notice. Retries once; failures are logged."""
    if pinned:
        with suppress(Exception):
            await client.unpin_chat_message(user_id, msg_id, both_sides=True)
    for attempt in (1, 2):
        try:
            await client.delete_messages(user_id, msg_id)
            return
        except Exception as e:
            if attempt == 2:
                print(f"[WARN] could not delete maintenance notice {msg_id} in chat {user_id}: {e}", flush=True)
            else:
                await asyncio.sleep(1.0)


async def _expire_notice(client: Client, user_id: int, entry: dict) -> None:
    try:
        await asyncio.sleep(_NOTICE_SECONDS)
    except asyncio.CancelledError:                   # a newer command restarted the timer
        return
    if _maint_notices.get(user_id) is entry:
        del _maint_notices[user_id]
    await _remove_notice(client, user_id, entry["id"], entry.get("pinned", False))
    if _stored_notices.pop(user_id, None) is not None:
        _persist_notices()


async def _show_notice(client: Client, user_id: int) -> None:
    """Show the maintenance notice at the top of the user's chat for a few seconds (one at a time)."""
    entry = _maint_notices.get(user_id)
    if entry:
        if entry["id"]:                              # already shown: keep it up a bit longer
            entry["task"].cancel()
            entry["task"] = asyncio.create_task(_expire_notice(client, user_id, entry))
        return                                       # (id 0 = being sent right now by another message)
    entry = {"id": 0, "task": None, "pinned": False}
    _maint_notices[user_id] = entry                  # claim first so parallel messages don't send twice
    try:
        sent = await client.send_message(user_id, MAINTENANCE_TEXT)
    except Exception:
        _maint_notices.pop(user_id, None)
        return
    entry["id"] = sent.id
    _stored_notices[user_id] = sent.id               # remembered until it is removed (survives a restart)
    _persist_notices()
    entry["task"] = asyncio.create_task(_expire_notice(client, user_id, entry))
    if not _PIN_NOTICE:
        return
    with suppress(Exception):
        # both_sides=True: pinned for the user too, so it appears in the bar at the top of the chat
        svc = await client.pin_chat_message(user_id, sent.id, disable_notification=True, both_sides=True)
        entry["pinned"] = True
        if hasattr(svc, "delete"):                   # remove the "bot pinned a message" service line
            with suppress(Exception):
                await svc.delete()


_notices_loaded = False


def _ensure_notices_loaded() -> None:
    global _notices_loaded
    if not _notices_loaded:
        _notices_loaded = True
        _load_stored_notices()



# ── Maintenance mode: runs before every other handler (group -3) ──────
# Everyone except admins / sudo / premium users gets one simple text and nothing else runs.

@Client.on_message(filters.private & filters.incoming, group=-3)
async def maintenance_message_gate(client: Client, message: Message) -> None:
    user = message.from_user
    if not user:
        return
    _ensure_notices_loaded()
    if user.id in _stored_notices and user.id not in _maint_notices:   # leftover from a restart / old version
        await _drop_stored_notice(client, user.id)
    if not _maintenance_blocks(user.id):         # False (let through) or None (unknown)
        return
    with suppress(Exception):                    # the command / message disappears from the chat
        await message.delete()
    await _show_notice(client, user.id)          # notice, gone again after a few seconds
    message.stop_propagation()                   # nothing else runs for this message

@Client.on_callback_query(group=-3)
async def maintenance_callback_gate(_: Client, query: CallbackQuery) -> None:
    if not _maintenance_blocks(query.from_user.id):     # False (let through) or None (unknown)
        return
    with suppress(Exception):
        await query.answer(MAINTENANCE_TEXT, show_alert=True)
    query.stop_propagation()

# ── /botsettings command ──────────────────────────────────────────────

@Client.on_message(filters.command(["botsettings", "botsetting", "bsetting", "bsettings"]) & filters.private)
async def botsettings_handler(client: Client, message: Message) -> None:
    if not await _require_message(client, message):
        return

    # command deleted, the /start (or whatever panel is open) message turns into the Bot Settings screen
    await panel.show(client, message, _settings_text(), _settings_keyboard())

# ── bset: buttons (main panel, Set Channel, Log/News/Sudo, Private Links) ──

@Client.on_callback_query(filters.regex(r"^bset:"))
async def botsettings_callback(client: Client, query: CallbackQuery) -> None:
    if not await _require_callback(query):
        return
    user_id = query.from_user.id

    parts  = query.data.split(":", 2)   # ["bset", action, key?]
    action = parts[1]
    key    = parts[2] if len(parts) > 2 else None

    _pending.pop(user_id, None)         # leaving a screen cancels a half-finished Set
    staged = _staged.pop(user_id, None)   # only the Confirm tap uses it, any other tap discards it

    # ── close ─────────────────────────────────────────────────────────
    if action == "close":
        await query.message.delete()
        await query.answer()
        return

    # ── back → main panel ──────────────────────────────────────────────
    if action == "back":
        await query.message.edit_text(
            _settings_text(),
            reply_markup=_settings_keyboard(),
        )
        await query.answer()
        return

    # ── Set Variables → Cookies / Sudo / Premium User ──────────────────────────
    if action == "setvar":
        await query.message.edit_text(_vars_text(), reply_markup=_vars_keyboard())
        await query.answer()
        return

    # ── Premium User → Set / Remove / Back ──────────────────────────────
    if action == "pview":
        await query.message.edit_text(_premium_text(), reply_markup=_premium_keyboard())
        await query.answer()
        return

    if action in ("pset", "prem"):
        _pending[user_id] = "premium_set" if action == "pset" else "premium_remove"
        title = "Set Premium User" if action == "pset" else "Remove Premium User"
        hint  = _PREMIUM_SET_HINT if action == "pset" else _PREMIUM_REMOVE_HINT
        await query.message.edit_text(
            f"{title}\n\n{hint}", reply_markup=_premium_input_keyboard(),
        )
        await query.answer()
        return

    # ── Cookies → Upload File / Paste Base64 / Back ─────────────────────
    if action == "cookies":
        await query.message.edit_text(_cookies_text(), reply_markup=_cookies_keyboard())
        await query.answer()
        return

    # ── Set Channel → Log Channel / Force Sub / News Channel ────────────
    if action == "setch":
        await query.message.edit_text(
            _SET_CHANNEL_TEXT,
            reply_markup=_set_channel_keyboard(),
        )
        await query.answer()
        return

    # ── True/False variables (Maintenance) ────────────────────────────────
    if action == "boolview" and key in _BOOL_VARS:
        await query.message.edit_text(
            _bool_detail_text(key),
            reply_markup=_bool_keyboard(key),
        )
        await query.answer()
        return

    if action == "setbool" and key:
        var_key, _, flag = key.partition(":")
        if var_key in _BOOL_VARS and flag in ("0", "1"):
            if var_key == "maintenance" and flag == "1" and not config.ADMIN_IDS:
                await query.answer(
                    "Set ADMIN_IDS (or add a Sudo user) first. Otherwise nobody could switch maintenance off again.",
                    show_alert=True,
                )
                return
            store.set(var_key, flag == "1")
            try:
                await query.message.edit_text(
                    _bool_detail_text(var_key),
                    reply_markup=_bool_keyboard(var_key),
                )
            except MessageNotModified:   # tapped the value that is already set
                pass
            if var_key == "maintenance":
                # short toast at the top of the chat (2-3 sec), admins only
                await query.answer("Bot is under maintenance." if flag == "1" else "Bot is active.")
            else:
                await query.answer(f"{_BOOL_VARS[var_key]['var']} set to {flag == '1'}")
            return

    # ── verify → step 1: check the bot can post in the channel, top toast ──
    if action == "verify" and key == "log_channel":
        if not staged or staged[0] != key:
            await query.answer("Nothing to verify. Send the value again.", show_alert=True)
            return
        value = staged[1]
        try:
            await _bot_api_send(value, "✅ Log channel connected.")
        except Exception as e:
            _staged[user_id] = (key, value, False)          # stay on Verify, can retry
            await query.answer(
                f"⚠️ Could not verify ({type(e).__name__}). Add the bot to the channel "
                "as an admin with Post Messages.",
                show_alert=True,
            )
            return
        _staged[user_id] = (key, value, True)
        await query.answer("✅ Verified.")                  # top toast
        try:
            await query.message.edit_text(
                _confirm_text(key, value, True), reply_markup=_confirm_keyboard(key, True),
            )
        except MessageNotModified:
            pass
        return

    # ── update → step 2: save the value, top toast ──────────────────────
    if action == "update" and key in ("log_channel", "news_channel"):
        if not staged or staged[0] != key or not staged[2]:
            await query.answer("Nothing to update. Send the value again.", show_alert=True)
            return
        store.set(key, staged[1])
        await query.answer(f"✅ {_LABELS[key]} updated.")  # top toast
        try:
            await query.message.edit_text(
                _detail_text(key), reply_markup=_detail_keyboard(key),
            )
        except MessageNotModified:
            pass
        return

    # ── view → show detail (SET / RESET / BACK) ────────────────────────
    if action == "view" and key in _LABELS:
        await query.message.edit_text(
            _detail_text(key),
            reply_markup=_detail_keyboard(key),
        )
        await query.answer()
        return

    # ── reset → clear value, return to main panel ──────────────────────
    if action == "reset" and key in _LABELS:
        if key == "sudo":
            store.clear_sudo_users()                 # clears the saved sudo list (env ADMIN_IDS stay)
        else:
            store.set(key, None)
        if key == "sudo":
            await query.message.edit_text(
                f"{_LABELS[key]} has been reset.\n\n" + _vars_text(),
                reply_markup=_vars_keyboard(),
            )
        else:
            await query.message.edit_text(
                f"{_LABELS[key]} has been reset.\n\n" + _settings_text(),
                reply_markup=_settings_keyboard(),
            )
        await query.answer(f"{_LABELS[key]} reset.")
        return

    # ── set → prompt admin to type new value ───────────────────────────
    if action == "set" and key in _LABELS:
        _pending[user_id] = key
        _prompt[user_id] = (query.message.chat.id, query.message.id,
                            getattr(query.message, "reply_to_message_id", None))
        await query.message.edit_text(
            _log_set_text() if key == "log_channel"
            else _news_set_text() if key == "news_channel"
            else f"Set {_LABELS[key]}\n\n{_HINTS[key]}",
            reply_markup=_input_keyboard(key),
        )
        await query.answer()
        return

    await query.answer()

# ── fsub: buttons (Force Sub, Custom Message, Custom Button) ───────────

@Client.on_callback_query(filters.regex(r"^fsub:"))
async def fsub_callback(_: Client, query: CallbackQuery) -> None:
    if not await _require_callback(query):
        return
    user_id = query.from_user.id

    _, action, *rest = query.data.split(":")
    key = rest[0] if rest else None
    _pending.pop(user_id, None)
    staged = _staged.pop(user_id, None)     # only Verify / Update use it, any other tap discards it

    # ── verify → step 1: check the typed value, top toast ──────────────
    if action == "verify" and key in _FSUB_ITEM_INFO:
        if not staged or staged[0] != key:
            await query.answer("Nothing to verify. Send the value again.", show_alert=True)
            return
        value = staged[1]
        problem = _fsub_problem(key, value)
        if problem:
            _staged[user_id] = (key, value, False)      # stay on Verify
            await query.answer(problem, show_alert=True)
            return
        _staged[user_id] = (key, value, True)
        await query.answer("✅ Verified.")              # top toast
        await _fsub_edit(query, _fsub_staged_text(key, value, True),
                         _fsub_staged_keyboard(key, True))
        return

    # ── update → step 2: save the value, top toast ─────────────────────
    if action == "update" and key in _FSUB_ITEM_INFO:
        if not staged or staged[0] != key or not staged[2]:
            await query.answer("Nothing to update. Send the value again.", show_alert=True)
            return
        store.set(key, staged[1])
        await query.answer(f"✅ {_FSUB_ITEMS[key][0]} updated.")   # top toast
        await _fsub_edit(query, _fsub_item_text(key), _fsub_item_keyboard(key))
        return

    if action == "menu":
        await _fsub_edit(query, _fsub_menu_text(), _fsub_menu_keyboard(), md=True)

    elif key in _FSUB_ITEMS:
        label, hint = _FSUB_ITEMS[key]
        if action == "view":
            await _fsub_edit(query, _fsub_item_text(key), _fsub_item_keyboard(key))
        elif action == "set":
            _pending[user_id] = key
            _prompt[user_id] = (query.message.chat.id, query.message.id, None)
            await _fsub_edit(query, _fsub_set_text(key), _fsub_input_keyboard())
        elif action == "reset":
            store.set(key, "")
            await _fsub_edit(query, f"{label} has been reset.\n\n" + _fsub_menu_text(),
                             _fsub_menu_keyboard(), md=True)

    await query.answer()

# ── Text input: the admin typed the new value ─────────────────────────
# group=-2 so it runs before the cookies paste handler below (-1) and the link handler (0); every path ends in stop_propagation()
# so the typed value is never treated as a link.

@Client.on_message(filters.private & filters.text & filters.create(_is_pending), group=-2)
async def pending_input(client: Client, message: Message) -> None:
    user_id = message.from_user.id
    key     = _pending.get(user_id)
    value   = message.text.strip()

    # A command (e.g. /botsettings) cancels the Set and runs normally
    if value.startswith("/"):
        _pending.pop(user_id, None)
        message.continue_propagation()

    if key in ("premium_set", "premium_remove"):
        await _input_premium(message, key, value)
    elif key == "sudo":
        _pending.pop(user_id, None)
        await _input_sudo(message, value)
    elif key in _VARS:
        _pending.pop(user_id, None)
        await _input_channel(client, message, key, value)
    elif key in _FSUB_ITEMS:
        await _input_fsub(client, message, key, value)
    else:
        _pending.pop(user_id, None)

    message.stop_propagation()


# ═════════════════════════════════════════════════════════════════════════════
#  Cookies upload (opened from /botsettings → Set Variables → Cookies)
# ═════════════════════════════════════════════════════════════════════════════

# admin user_ids who just tapped "Upload Cookies" and whose next document should be saved.
# Persisted to disk so an in-flight upload isn't silently lost if the bot process restarts
# between the "Upload Cookies" tap and the document actually being sent.
_AWAITING_COOKIES_STATE_FILE = os.path.join(os.path.dirname(__file__), "..", ".awaiting_cookies.json")


def _load_awaiting_cookies() -> set[int]:
    try:
        with open(_AWAITING_COOKIES_STATE_FILE, "r", encoding="utf-8") as f:
            return set(json.load(f))
    except Exception:
        return set()


def _save_awaiting_cookies() -> None:
    try:
        with open(_AWAITING_COOKIES_STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(list(_awaiting_cookies), f)
    except Exception as exc:
        log.warning("Failed to persist awaiting-cookies state: %s", exc)


_awaiting_cookies: set[int] = _load_awaiting_cookies()


# ── cookies upload (opened from /botsettings -> Set Variables -> Cookies) ─────
# The two buttons below are shown on the Cookies screen above (callback_data botsetting:set_cookies_*).

@Client.on_callback_query(filters.regex(r"^botsetting:set_cookies_file$"))
async def set_cookies_file_cb(client: Client, query: CallbackQuery):
    if not query.from_user or query.from_user.id not in config.ADMIN_IDS:
        await query.answer(messages.NOT_ADMIN, show_alert=True)
        return
    _awaiting_cookies.add(query.from_user.id)
    _save_awaiting_cookies()
    await query.answer()
    await query.message.reply_text(messages.SEND_COOKIES_FILE_PROMPT, quote=True)


@Client.on_callback_query(filters.regex(r"^botsetting:set_cookies_b64$"))
async def set_cookies_b64_cb(client: Client, query: CallbackQuery):
    if not query.from_user or query.from_user.id not in config.ADMIN_IDS:
        await query.answer(messages.NOT_ADMIN, show_alert=True)
        return
    _awaiting_cookies.add(query.from_user.id)
    _save_awaiting_cookies()
    await query.answer()
    await query.message.reply_text(messages.SEND_COOKIES_B64_PROMPT, quote=True)


@Client.on_message(filters.command("cancel") & filters.private)
async def cancel_cookies_cmd(client: Client, message: Message):
    # Only admins can be waiting for a cookies upload; for everyone else /cancel just disappears.
    if message.from_user and message.from_user.id in _awaiting_cookies:
        _awaiting_cookies.discard(message.from_user.id)
        _save_awaiting_cookies()
        await panel.notice(client, message, messages.COOKIES_UPLOAD_CANCELLED)
    else:
        await panel.drop_command(message)


def _looks_like_cookies(content: str) -> bool:
    return bool(
        content.strip()
        and ("\t" in content or "netscape" in content.lower() or content.strip().startswith("#"))
    )


def _save_cookies_content(content: str) -> None:
    dest = os.path.abspath(config.COOKIES_FILE)
    tmp_path = dest + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        f.write(content)
    os.replace(tmp_path, dest)


@Client.on_message(
    filters.text & filters.private & admin_filter & ~filters.command(["cancel"]),
    group=-1,
)
async def receive_cookies_text(client: Client, message: Message):
    # group=-1 so this runs *before* downloader.link_handler (group 0) — pyrogram
    # only invokes the first matching handler per group, so without a lower group
    # here, any pasted COOKIES_B64 text would be swallowed by the "not a valid
    # YouTube link" handler before this one ever ran.
    if message.from_user.id not in _awaiting_cookies:
        return
    text = (message.text or "").strip()
    if not text or text.startswith("/"):
        return

    # Strip whitespace/newlines a user might introduce when pasting on mobile.
    cleaned = "".join(text.split())
    try:
        decoded = base64.b64decode(cleaned, validate=True)
        content = decoded.decode("utf-8")
    except (binascii.Error, ValueError, UnicodeDecodeError):
        await message.reply_text(messages.COOKIES_INVALID_BASE64, quote=True)
        raise StopPropagation

    if not _looks_like_cookies(content):
        await message.reply_text(messages.COOKIES_INVALID_BASE64, quote=True)
        raise StopPropagation

    _awaiting_cookies.discard(message.from_user.id)
    _save_awaiting_cookies()

    _save_cookies_content(content)
    log.info(
        "Cookies file saved from pasted COOKIES_B64 by admin %s -> %s",
        message.from_user.id,
        os.path.abspath(config.COOKIES_FILE),
    )
    durable = await cookies_store.save(content)     # keep a copy that survives restarts
    await message.reply_text(
        messages.COOKIES_SAVED if durable else messages.COOKIES_SAVED_NOT_DURABLE, quote=True
    )
    raise StopPropagation


@Client.on_message(filters.document & filters.private & admin_filter)
async def receive_cookies(client: Client, message: Message):
    if message.from_user.id not in _awaiting_cookies:
        # Admin sent a document without tapping "Upload Cookies" first — don't
        # silently swallow it, tell them what to do instead.
        await message.reply_text(
            "I'm not expecting a file right now. Open /botsettings -> Set Variables "
            "-> Cookies and tap Upload File first, then send the cookies.txt file.",
            quote=True,
        )
        return
    _awaiting_cookies.discard(message.from_user.id)
    _save_awaiting_cookies()

    document = message.document
    if document.file_size and document.file_size > 1 * 1024 * 1024:
        await message.reply_text(messages.COOKIES_UPLOAD_TOO_LARGE, quote=True)
        return

    file_name = (document.file_name or "").lower()
    if file_name and not file_name.endswith((".txt", ".cookies")):
        await message.reply_text(messages.COOKIES_INVALID_FILE, quote=True)
        return

    tmp_path = os.path.abspath(config.COOKIES_FILE + ".tmp")
    try:
        await client.download_media(message, file_name=tmp_path)
    except Exception as exc:
        log.warning("Failed to download cookies document: %s", exc)
        await message.reply_text(messages.COOKIES_INVALID_FILE, quote=True)
        return

    if not os.path.exists(tmp_path):
        log.warning("download_media reported success but tmp cookies file is missing: %s", tmp_path)
        await message.reply_text(messages.COOKIES_INVALID_FILE, quote=True)
        return

    try:
        with open(tmp_path, "r", encoding="utf-8", errors="ignore") as f:
            content = f.read()
    except Exception:
        os.remove(tmp_path)
        await message.reply_text(messages.COOKIES_INVALID_FILE, quote=True)
        return

    looks_like_cookies = (
        "\t" in content
        or "netscape" in content.lower()
        or content.strip().startswith("#")
    )
    if not content.strip() or not looks_like_cookies:
        os.remove(tmp_path)
        await message.reply_text(messages.COOKIES_INVALID_FILE, quote=True)
        return

    os.replace(tmp_path, os.path.abspath(config.COOKIES_FILE))
    log.info("Cookies file saved by admin %s -> %s", message.from_user.id, os.path.abspath(config.COOKIES_FILE))
    durable = await cookies_store.save(content)     # keep a copy that survives restarts
    await message.reply_text(
        messages.COOKIES_SAVED if durable else messages.COOKIES_SAVED_NOT_DURABLE, quote=True
    )
