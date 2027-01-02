import time

from aiogram import Bot, F, Router
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message

from .. import keyboards as kb
from ..config import config
from ..db import db, order_code, topup_code
from ..services import DuplicateReceipt, level_info, money, cancel_topup, submit_receipt, safe_send
from ..subscription import missing_channels, subscribe_kb, subscribe_text
from ..texts import t

router = Router(name="user")


async def ensure_user(tg_user, ref_by: int | None = None) -> tuple[dict, bool]:
    return await db.upsert_user(tg_user.id, tg_user.username, tg_user.first_name, ref_by)


async def send_welcome(message: Message, lang: str):
    await message.answer(t(lang, "welcome"), reply_markup=kb.main_menu(lang))


@router.message(CommandStart())
async def cmd_start(message: Message, command: CommandObject, bot: Bot, state: FSMContext):
    await state.clear()
    if config.owner_code and command.args == f"owner_{config.owner_code}":
        if config.overrides.get("owner_claimed") and message.from_user.id not in config.admin_ids:
            return await message.answer("⛔ Ин истинод аллакай истифода шудааст.")
        await ensure_user(message.from_user)
        await db.add_admin(message.from_user.id)
        await db.set_setting("owner_claimed", str(message.from_user.id))
        return await message.answer("✅ <b>Шумо админи бот шудед!</b>\n\nПанел: /panel ё тугмаи «🛠 Панел» дар поён\n"
                                    "Аввал: /panel → 💳 Реквизитҳо — рақами кортҳоро гузоред.",
                                    reply_markup=kb.reply_menu("tj", message.from_user.id))
    ref_by = None
    if command.args and command.args.startswith("ref_") and command.args[4:].isdigit():
        ref_by = int(command.args[4:])
    user, is_new = await ensure_user(message.from_user, ref_by)
    if user["banned"]:
        return
    if is_new and user["ref_by"]:
        referrer = await db.get_user(user["ref_by"])
        await safe_send(bot, user["ref_by"], t(referrer["lang"], "new_ref"))
    lang = user["lang"]
    await message.answer(t(lang, "menu_hint"), reply_markup=kb.reply_menu(lang, message.from_user.id))
    await send_welcome(message, lang)


@router.message(Command("id"))
async def cmd_id(message: Message):
    await message.answer(f"🆔 Telegram ID: <code>{message.from_user.id}</code>")


@router.message(F.text.endswith("Меню"))
async def menu_button(message: Message, state: FSMContext):
    await state.clear()
    user, _ = await ensure_user(message.from_user)
    await send_welcome(message, user["lang"])


@router.callback_query(F.data == "m:home")
async def cb_home(call: CallbackQuery):
    user, _ = await ensure_user(call.from_user)
    await call.message.edit_text(t(user["lang"], "welcome"), reply_markup=kb.main_menu(user["lang"]))
    await call.answer()


@router.callback_query(F.data == "m:donate")
async def cb_donate(call: CallbackQuery):
    user, _ = await ensure_user(call.from_user)
    await call.message.edit_text(t(user["lang"], "donate_title"), reply_markup=kb.donate_menu(user["lang"]))
    await call.answer()


@router.callback_query(F.data == "m:profile")
async def cb_profile(call: CallbackQuery, bot: Bot):
    user, _ = await ensure_user(call.from_user)
    me = await bot.me()
    orders = await db.fetchone("SELECT COUNT(*) c FROM orders WHERE user_id=? AND status='done'", user["id"])
    text = t(user["lang"], "profile", id=user["id"], balance=money(user["balance"], user["currency"]),
             orders=orders["c"], level=level_info(user["total_spent"])["title"], ref_pct=f"{config.referral_percent:g}",
             refs=await db.referrals_count(user["id"]), ref_earned=money(user["ref_earned"], user["currency"]),
             ref_link=f"https://t.me/{me.username}?start=ref_{user['id']}", recent=await _recent_orders(user))
    await call.message.edit_text(text, reply_markup=kb.back_menu(user["lang"]))
    await call.answer()


STATUS_ICON = {"unpaid": "⏳", "processing": "🔄", "done": "✅", "cancelled": "❌"}


async def _recent_orders(user: dict) -> str:
    orders = await db.user_orders(user["id"], 5)
    if not orders:
        return ""
    lines = "\n".join(f"{STATUS_ICON.get(o['status'], '•')} <code>{order_code(o['id'])}</code> · {o['title'][:30]} · "
                      f"{money(o['amount'], user['currency'])}" for o in orders)
    return t(user["lang"], "recent_orders", lines=lines)


@router.callback_query(F.data == "m:about")
async def cb_about(call: CallbackQuery):
    user, _ = await ensure_user(call.from_user)
    await call.message.edit_text(t(user["lang"], "about", users=await db.count_users()),
                                 reply_markup=kb.back_menu(user["lang"]))
    await call.answer()


@router.callback_query(F.data == "m:lang")
async def cb_lang(call: CallbackQuery):
    user, _ = await ensure_user(call.from_user)
    await call.message.edit_text(t(user["lang"], "lang_choose"), reply_markup=kb.lang_menu())
    await call.answer()


@router.callback_query(F.data == "m:cur")
async def cb_cur(call: CallbackQuery):
    user, _ = await ensure_user(call.from_user)
    await call.message.edit_text(t(user["lang"], "currency_choose"), reply_markup=kb.currency_menu())
    await call.answer()


@router.callback_query(F.data.startswith("set:lang:"))
async def cb_set_lang(call: CallbackQuery):
    lang = call.data.split(":")[2]
    if lang not in ("tj", "ru"):
        return await call.answer()
    await ensure_user(call.from_user)
    await db.set_user_field(call.from_user.id, "lang", lang)
    await call.answer(t(lang, "lang_set"))
    await call.message.answer(t(lang, "menu_hint"), reply_markup=kb.reply_menu(lang, call.from_user.id))
    await call.message.edit_text(t(lang, "welcome"), reply_markup=kb.main_menu(lang))


@router.callback_query(F.data.startswith("set:cur:"))
async def cb_set_cur(call: CallbackQuery):
    cur = call.data.split(":")[2]
    if cur not in ("TJS", "RUB"):
        return await call.answer()
    user, _ = await ensure_user(call.from_user)
    await db.set_user_field(user["id"], "currency", cur)
    await call.answer(t(user["lang"], "currency_set", cur="Сомонӣ" if cur == "TJS" else "Рубл ₽"))
    await call.message.edit_text(t(user["lang"], "welcome"), reply_markup=kb.main_menu(user["lang"]))


@router.callback_query(F.data == "sub:check")
async def cb_sub_check(call: CallbackQuery, bot: Bot):
    user, _ = await ensure_user(call.from_user)
    missing = await missing_channels(bot, call.from_user.id)
    if missing:  # show only the channels still left
        await call.answer(t(user["lang"], "sub_need_short"), show_alert=True)
        try:
            await call.message.edit_text(await subscribe_text(bot, user["lang"], missing),
                                         reply_markup=await subscribe_kb(bot, user["lang"], missing))
        except Exception:  # same channels as before: Telegram refuses an unchanged message
            pass
        return
    await call.answer()
    await call.message.edit_text(t(user["lang"], "sub_ok"))
    await send_welcome(call.message, user["lang"])


@router.callback_query(F.data == "m:nowebapp")
async def cb_no_webapp(call: CallbackQuery):
    await call.answer("Mini App ҳоло насб нашудааст (WEBAPP_URL).", show_alert=True)


@router.callback_query(F.data.startswith("top:cancel:"))
async def cb_cancel_topup(call: CallbackQuery, bot: Bot):
    topup = await db.get_topup(int(call.data.split(":")[2]))
    if not topup or topup["user_id"] != call.from_user.id:
        return await call.answer()
    if await cancel_topup(bot, topup["id"]):
        await call.message.edit_reply_markup(reply_markup=None)
    await call.answer()


_last_photo: dict[int, float] = {}  # user id -> time of the last photo we acted on
_seen_albums: dict[str, float] = {}  # media group id -> time


def _flooding(user_id: int, media_group_id: str | None) -> bool:
    """True for extra photos of an album and for photos sent faster than one per 3 seconds."""
    now = time.monotonic()
    if len(_seen_albums) > 1000:
        for key, ts in list(_seen_albums.items()):
            if now - ts > 600:
                del _seen_albums[key]
    if media_group_id:
        if media_group_id in _seen_albums:
            return True
        _seen_albums[media_group_id] = now
    if now - _last_photo.get(user_id, 0) < 3:
        return True
    _last_photo[user_id] = now
    return False


@router.message(F.photo)
async def receipt(message: Message, bot: Bot):
    if _flooding(message.from_user.id, message.media_group_id):
        return
    user, _ = await ensure_user(message.from_user)
    if user["banned"]:
        return
    try:
        topup = await submit_receipt(bot, user, message.photo[-1].file_id, message.photo[-1].file_unique_id)
    except DuplicateReceipt as e:
        return await message.answer(t(user["lang"], "receipt_dup", code=e.code))
    if not topup:
        pending = await db.review_topup(user["id"])
        if pending:
            return await message.answer(t(user["lang"], "receipt_in_review", code=topup_code(pending["id"])))
        return await message.answer(t(user["lang"], "receipt_no_request"))
    await message.answer(t(user["lang"], "receipt_received", code=topup_code(topup["id"])))


@router.message(F.document)
async def receipt_as_file(message: Message):
    user, _ = await ensure_user(message.from_user)
    if await db.waiting_topup(user["id"]):
        await message.answer("📸 Чекро ҳамчун <b>расм</b> (скриншот) фиристед, на файл.")
