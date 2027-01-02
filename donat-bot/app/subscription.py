"""Required channel subscription: customers must join every channel set in /panel (our own and sponsors')
before they can buy.

Channels are stored in the `sub_channel` setting, comma separated. Each entry is `@name`, or `-100…` id of a
private channel followed by its invite link: `-1001234567890|https://t.me/+AbCd`.
"""
import logging
import time

from aiogram import BaseMiddleware, Bot
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message, TelegramObject

from .config import config
from .texts import t

log = logging.getLogger(__name__)
MAX_CHANNELS = 10
_ok_until: dict[int, float] = {}   # user id -> time until which the last positive check is trusted
_warned: dict[str, float] = {}     # channel -> last time admins were told the bot can't check it
_titles: dict[str, tuple[float, str]] = {}


def parse_entry(entry: str) -> tuple[str, str]:
    """'@name' -> ('@name', 'https://t.me/name'); '-100…|https://t.me/+x' -> ('-100…', 'https://t.me/+x')."""
    chat, _, link = entry.strip().partition("|")
    if not link and chat.startswith("@"):
        link = f"https://t.me/{chat[1:]}"
    return chat, link


def channel_url(entry: str) -> str:
    return parse_entry(entry)[1] or config.reviews_url


async def channel_title(bot: Bot, entry: str) -> str:
    chat, _ = parse_entry(entry)
    cached = _titles.get(chat)
    if cached and cached[0] > time.time():
        return cached[1]
    title = chat
    try:
        title = (await bot.get_chat(chat)).title or chat
    except Exception:
        pass
    _titles[chat] = (time.time() + 3600, title[:40])
    return title[:40]


async def _warn_admins(bot: Bot, chat: str, error: Exception):
    if time.time() - _warned.get(chat, 0) < 3600:
        return
    _warned[chat] = time.time()
    for admin in config.admin_targets:
        try:
            await bot.send_message(admin, f"⚠️ Обунаро санҷида натавонистам ({chat}). Ботро ба канал ҳамчун "
                                          f"<b>админ</b> илова кунед.\n<code>{str(error)[:150]}</code>")
        except Exception:
            pass


async def missing_channels(bot: Bot, user_id: int) -> list[str]:
    """Channels the user has not joined yet. A channel the bot can't check (not its admin) never blocks
    customers; admins get a warning instead."""
    channels = config.sub_channels
    if not channels or user_id in config.admin_ids or _ok_until.get(user_id, 0) > time.time():
        return []
    missing = []
    for entry in channels:
        chat, _ = parse_entry(entry)
        try:
            member = await bot.get_chat_member(chat, user_id)
        except Exception as e:
            log.warning("subscription check %s failed: %s", chat, e)
            await _warn_admins(bot, chat, e)
            continue
        if member.status in ("left", "kicked"):
            missing.append(entry)
    if not missing:
        _ok_until[user_id] = time.time() + 600
    return missing


async def is_subscribed(bot: Bot, user_id: int) -> bool:
    return not await missing_channels(bot, user_id)


async def subscribe_kb(bot: Bot, lang: str, missing: list[str]) -> InlineKeyboardMarkup:
    rows = [[InlineKeyboardButton(text=f"📢 {await channel_title(bot, e)}", url=channel_url(e))] for e in missing]
    rows.append([InlineKeyboardButton(text=t(lang, "sub_check"), callback_data="sub:check", style="success")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def subscribe_text(bot: Bot, lang: str, missing: list[str]) -> str:
    names = "\n".join([f"• <b>{await channel_title(bot, e)}</b>" for e in missing])
    return t(lang, "sub_need", channels=names)


class SubscriptionMiddleware(BaseMiddleware):
    """Stops buying actions (donate menu, products, payment) for users who haven't joined the channels."""

    GUARDED_PREFIXES = ("m:donate", "sg:", "sc:", "sp:", "sm:")

    async def __call__(self, handler, event: TelegramObject, data: dict):
        if not config.sub_channels:
            return await handler(event, data)
        user = data.get("event_from_user")
        guarded = (isinstance(event, CallbackQuery) and (event.data or "").startswith(self.GUARDED_PREFIXES)) or \
                  (isinstance(event, Message) and (event.text or "").startswith("/start"))
        if not user or not guarded:
            return await handler(event, data)
        bot: Bot = data["bot"]
        missing = await missing_channels(bot, user.id)
        if not missing:
            return await handler(event, data)
        from .db import db
        u = await db.get_user(user.id)
        lang = u["lang"] if u else "tj"
        if isinstance(event, CallbackQuery):
            await event.answer(t(lang, "sub_need_short"), show_alert=True)
            await event.message.answer(await subscribe_text(bot, lang, missing),
                                       reply_markup=await subscribe_kb(bot, lang, missing))
            return None
        await handler(event, data)  # /start still registers the user and shows the menu…
        if user.id in config.admin_ids:  # e.g. the owner link just made them admin
            return None
        await event.answer(await subscribe_text(bot, lang, missing), reply_markup=await subscribe_kb(bot, lang, missing))
        return None
