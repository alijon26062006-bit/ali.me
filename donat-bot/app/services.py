"""Business logic shared by the bot handlers and the Mini App API."""
import asyncio
import json
import re
import logging
import time
from datetime import datetime
from zoneinfo import ZoneInfo

from aiogram import Bot
from aiogram.types import BufferedInputFile, CopyTextButton, InlineKeyboardButton, InlineKeyboardMarkup

from .catalog import CATEGORY_BY_ID, PRODUCTS, get_product
from .config import config
from . import dcpay as dcpay_mod, receipt
from .dcpay import ADMIN_ERRORS, DCPayError, dcpay
from .db import db, order_code, topup_code
from .supplier import WRONG_ACCOUNT_CODES, supplier
from .texts import t

log = logging.getLogger(__name__)

LEVELS = [  # (min total spent, key, title, cashback-like referral percent)
    (0, "none", "Бе сатҳ"),
    (100, "bronze", "🥉 Харидори нав"),
    (500, "silver", "🥈 Харидори доимӣ"),
    (2000, "gold", "🥇 Харидори VIP"),
    (5000, "diamond", "💎 Легенда"),
]


async def apply_menu_button(bot: Bot):
    """Shows or removes the 'Мағоза' Mini App button next to the message field for every chat."""
    from aiogram.types import MenuButtonDefault, MenuButtonWebApp, WebAppInfo
    try:
        if config.menu_button:
            await bot.set_chat_menu_button(menu_button=MenuButtonWebApp(text="Мағоза",
                                                                        web_app=WebAppInfo(url=config.webapp_url + "/")))
        else:
            await bot.set_chat_menu_button(menu_button=MenuButtonDefault())
    except Exception as e:
        log.warning("menu button: %s", e)


class ShopError(Exception):
    """Error shown to the user as-is."""


def money(amount: float, currency: str = "TJS") -> str:
    if currency == "RUB":
        return f"{amount / config.rub_rate:,.0f} ₽".replace(",", " ")
    return f"{amount:,.2f} см".replace(",", " ")


def level_info(total_spent: float) -> dict:
    current = LEVELS[0]
    nxt = None
    for lvl in LEVELS:
        if total_spent >= lvl[0]:
            current = lvl
        elif nxt is None:
            nxt = lvl
    progress = 100 if not nxt else int((total_spent - current[0]) / (nxt[0] - current[0]) * 100)
    return {"key": current[1], "title": current[2], "progress": progress,
            "next_title": nxt[2] if nxt else None, "next_left": round(nxt[0] - total_spent, 2) if nxt else 0}


async def safe_send(bot: Bot, chat_id: int, text: str, **kw):
    try:
        return await bot.send_message(chat_id, text, **kw)
    except Exception as e:
        log.warning("send to %s failed: %s", chat_id, e)


async def notify_user(bot: Bot, user_id: int, key: str, **kw):
    user = await db.get_user(user_id)
    lang = user["lang"] if user else "tj"
    text = t(lang, key, **kw)
    await db.notify(user_id, text)
    await safe_send(bot, user_id, text)


async def notify_admins(bot: Bot, text: str, markup: InlineKeyboardMarkup | None = None, photo: str | None = None,
                        ref: str | None = None):
    """Sends to every admin. With `ref` (top:<id> / ord:<id>) each copy is remembered so that when one admin
    handles it, close_admin_copies() updates all of them."""
    for chat_id in config.admin_targets:
        try:
            if photo:
                msg = await bot.send_photo(chat_id, photo, caption=text, reply_markup=markup)
            else:
                msg = await bot.send_message(chat_id, text, reply_markup=markup)
            if ref and msg:
                await db.remember_admin_msg(ref, chat_id, msg.message_id, text, bool(photo))
        except Exception as e:
            log.warning("admin notify %s failed: %s", chat_id, e)


async def remember_admin_copy(ref: str, message, admin=None):
    """Also track a copy an admin opened from /panel or is acting on right now. With `admin` (a Telegram user)
    their name is saved too, so the 'handled by' line can show it."""
    if admin:
        await db.upsert_user(admin.id, admin.username, admin.first_name)
    if message:
        await db.remember_admin_msg(ref, message.chat.id, message.message_id, message.html_text or "",
                                    message.caption is not None)


async def admin_name(admin_id: int | None) -> str:
    if not admin_id:
        return "🤖 худкор"
    u = await db.get_user(admin_id)
    if not u:
        return f"<code>{admin_id}</code>"
    return (u.get("first_name") or str(admin_id)) + (f" @{u['username']}" if u.get("username") else "")


async def close_admin_copies(bot: Bot, ref: str, line: str):
    """Writes who handled it under every admin's copy and removes the buttons there."""
    line = f"{line} · {datetime.now(ZoneInfo(config.timezone)).strftime('%d.%m %H:%M')}"
    for row in await db.pop_admin_msgs(ref):
        limit = 1024 if row["photo"] else 4096
        body = row["body"][: limit - len(line) - 10]
        try:
            if row["photo"]:
                await bot.edit_message_caption(chat_id=row["chat_id"], message_id=row["message_id"],
                                               caption=f"{body}\n\n{line}", reply_markup=None)
            else:
                await bot.edit_message_text(f"{body}\n\n{line}", chat_id=row["chat_id"],
                                            message_id=row["message_id"], reply_markup=None)
        except Exception:
            try:
                await bot.edit_message_reply_markup(chat_id=row["chat_id"], message_id=row["message_id"],
                                                    reply_markup=None)
            except Exception:
                pass


async def handled_text(kind: str, row: dict | None) -> str:
    """'Already handled' alert: what happened and by whom."""
    if not row:
        return "Ёфт нашуд"
    who = await admin_name(row.get("handled_by")) if row.get("handled_by") else "—"
    status = {"approved": "✅ қабул шуд", "rejected": "❌ рад шуд", "cancelled": "бекор шуд", "done": "✅ иҷро шуд",
              "review": "дар санҷиш", "waiting": "интизори чек", "processing": "дар раванд"}.get(row["status"], row["status"])
    return f"Аллакай коркард шудааст: {status}\n👤 {who}"


def user_link(user: dict) -> str:
    name = user.get("first_name") or "user"
    uname = f" @{user['username']}" if user.get("username") else ""
    return f'<a href="tg://user?id={user["id"]}">{name}</a>{uname} (<code>{user["id"]}</code>)'


# ---------------------------------------------------------------- orders
async def build_items(raw_items: list[dict]) -> tuple[list[dict], float, str]:
    if not raw_items:
        raise ShopError("Маҳсулот интихоб нашудааст")
    items, total, category = [], 0.0, None
    for raw in raw_items[:20]:
        product = await get_product(str(raw.get("product_id")))
        qty = max(1, min(int(raw.get("qty", 1)), 50))
        if not product:
            raise ShopError("Маҳсулот ёфт нашуд ё дастрас нест")
        if category and product["category"] != category:
            raise ShopError("Маҳсулот бояд аз як бозӣ бошанд")
        category = product["category"]
        items.append({"product_id": product["id"], "title": product["title"], "sku": product.get("sku", ""),
                      "dx_quantity": product.get("dx_quantity"), "price": product["price"], "qty": qty,
                      "cost_usd": product.get("price_usd"),  # supplier price at order time, for reports
                      "field_keys": [f["key"] for f in product.get("fields", [])]})
        total += product["price"] * qty
    title = ", ".join(f"{i['title']}" + (f" ×{i['qty']}" if i["qty"] > 1 else "") for i in items)
    cat = CATEGORY_BY_ID.get(category)
    if cat and cat["title"] != title:
        title = f"{title} ({cat['title']})"
    return items, round(total, 2), title


def clean_fields(items: list[dict], fields: dict | None, game_uid: str) -> dict:
    """Validates what the customer typed against the fields the products need."""
    keys = items[0]["field_keys"] or ["player_id"]
    fields = {k: str(v).strip() for k, v in (fields or {}).items() if k in keys}
    if keys[0] not in fields and game_uid:
        fields[keys[0]] = game_uid.strip()
    for k in keys:
        v = fields.get(k, "")
        if k == "telegram_username":
            v = "@" + v.lstrip("@")
            ok = re.fullmatch(r"@[A-Za-z0-9_]{4,32}", v)
        elif k == "clan_id":
            v = v.replace(" ", "")
            ok = re.fullmatch(r"\d{5,15}", v)
        elif k == "player_id":
            v = v.replace(" ", "")
            ok = re.fullmatch(r"[A-Za-z0-9_-]{3,32}", v)
        else:
            ok = 1 <= len(v) <= 64
        if not ok:
            raise ShopError({"player_id": "ID-и бозиро дуруст ворид кунед", "clan_id": "ID-и гилдияро дуруст ворид кунед (танҳо рақам)"}
                            .get(k, f"{k}: нодуруст"))
        fields[k] = v
    return fields


async def create_order(bot: Bot, user: dict, raw_items: list[dict], game_uid: str, method: str,
                       fields: dict | None = None) -> dict:
    if user.get("banned"):
        raise ShopError("⛔")
    items, total, title = await build_items(raw_items)
    fields = clean_fields(items, fields, game_uid)
    game_uid = next(iter(fields.values()))
    for item in items:
        item.pop("field_keys", None)

    if method == "balance":
        order_id = await db.create_order(user["id"], items, title, total, game_uid, "balance", "unpaid", fields)
        if not await db.change_balance(user["id"], -total, "purchase", order_code(order_id)):
            await db.set_order_status(order_id, "cancelled", note="insufficient balance")
            raise ShopError("Баланс нокифоя аст")
        await db.set_order_status(order_id, "processing", only_from="unpaid")
        await queue_order(bot, order_id)
        return {"order": order_code(order_id), "status": "processing"}

    pm = config.method(method)
    if not pm:
        raise ShopError("Тарзи пардохт нодуруст")
    await check_request_limits(user)
    order_id = await db.create_order(user["id"], items, title, total, game_uid, method, "unpaid", fields)
    topup = await create_topup(bot, user, total, method, order_id=order_id)
    return {"order": order_code(order_id), "topup": topup["code"], "status": "unpaid", "amount": topup["amount"],
            "pay_url": topup["pay_url"]}


async def pay_order_from_balance(bot: Bot, order_id: int) -> bool:
    order = await db.get_order(order_id)
    if not order or order["status"] != "unpaid":
        return False
    if not await db.change_balance(order["user_id"], -order["amount"], "purchase", order_code(order_id)):
        return False
    if not await db.set_order_status(order_id, "processing", only_from="unpaid"):
        await db.change_balance(order["user_id"], order["amount"], "refund", order_code(order_id))
        return False
    await queue_order(bot, order_id)
    return True


def order_fields(order: dict) -> dict:
    try:
        fields = json.loads(order.get("fields") or "{}")
    except ValueError:
        fields = {}
    return fields or {"player_id": order["game_uid"]}


# ---------------------------------------------------------------- delivery queue
# Paid orders go into a queue; a few workers send them to the supplier, whose rate limiter keeps us under
# its per-minute limit (extra orders just wait). Orders the supplier refused for lack of balance wait in
# the DB with note "waiting balance" until balance_watcher sees enough money and queues them again.
DELIVERY_QUEUE: asyncio.Queue[int] = asyncio.Queue()
QUEUED_NOTE = "queued"
WAITING_BALANCE_NOTE = "waiting balance"
_low_balance_alerted = False


async def queue_order(bot: Bot, order_id: int, notify: bool = True):
    order = await db.get_order(order_id)
    if not order or order["status"] != "processing":
        return
    await db.set_order_status(order_id, "processing", note=QUEUED_NOTE)
    if notify:
        await notify_user(bot, order["user_id"], "order_processing", code=order_code(order_id), title=order["title"],
                          uid=order["game_uid"])
    DELIVERY_QUEUE.put_nowait(order_id)


async def delivery_worker(bot: Bot):
    while True:
        order_id = await DELIVERY_QUEUE.get()
        try:
            await start_fulfillment(bot, order_id, notify=False)
        except Exception:
            log.exception("delivery of order %s", order_id)
        finally:
            DELIVERY_QUEUE.task_done()


async def requeue_unsent_orders():
    """After a restart: paid orders that never reached the supplier go back into the queue."""
    for order in await db.orders_by_status("processing", limit=1000):
        if order["note"] in (None, "", QUEUED_NOTE):
            DELIVERY_QUEUE.put_nowait(order["id"])


def _remaining_usd(order: dict) -> float:
    """Supplier cost (USD) of the units of an order not sent yet; 0 if unknown."""
    total = 0.0
    for item in json.loads(order["items"]):
        product = PRODUCTS.get(item["product_id"]) or {}
        left = item["qty"] - len(item.get("refs", []))
        total += float(product.get("price_usd") or 0) * max(left, 0)
    return total


async def send_waiting_orders(bot: Bot) -> int:
    """One pass: queue the orders that wait for supplier balance, oldest first, while the balance covers them."""
    global _low_balance_alerted
    waiting = [o for o in reversed(await db.orders_by_status("processing", limit=1000))
               if o["note"] == WAITING_BALANCE_NOTE]
    if not waiting:
        _low_balance_alerted = False
        return 0
    balance = await supplier.balance_usd()
    if balance is None:
        return 0
    sent = 0
    for order in waiting:
        need = _remaining_usd(order)
        if balance + 1e-9 < need or (need == 0 and balance <= 0):
            break  # keep the queue order: a cheaper later order doesn't jump ahead
        balance -= need
        await queue_order(bot, order["id"], notify=False)
        sent += 1
    if sent:
        left = len(waiting) - sent
        await notify_admins(bot, f"✅ Баланси {supplier.short} пур шуд: {sent} фармоиш ба навбат фиристода шуд."
                                 + (f"\n⏳ Боз {left} фармоиш интизори баланс аст." if left else ""))
        if not left:
            _low_balance_alerted = False
    return sent


async def balance_watcher(bot: Bot):
    """Every minute: send orders that wait for supplier balance as soon as it is topped up."""
    while True:
        await asyncio.sleep(60)
        if not supplier.enabled:
            continue
        try:
            await send_waiting_orders(bot)
        except Exception:
            log.exception("balance watcher")


async def start_fulfillment(bot: Bot, order_id: int, notify: bool = True):
    """Sends every unit of every item to the supplier. Units already accepted (ref saved) are not re-sent,
    so the admin 'retry' button only orders what is missing."""
    order = await db.get_order(order_id)
    if not order or order["status"] != "processing":
        return
    items = json.loads(order["items"])
    code = order_code(order_id)
    if notify:
        await notify_user(bot, order["user_id"], "order_processing", code=code, title=order["title"],
                          uid=order["game_uid"])
    fields = order_fields(order)
    errors = []
    for item in items:
        refs = item.setdefault("refs", [])
        for _ in range(item["qty"] - len(refs)):
            r = await supplier.deliver(item.get("sku", ""), fields, item.get("dx_quantity"), code)
            if r.status in ("done", "pending") and r.ref:
                refs.append(r.ref)
                if r.delivery:
                    item.setdefault("delivery", []).extend(r.delivery)
            else:
                errors.append(r)
                break
        await db.update_order_items(order_id, items)

    if not errors:
        await db.set_order_status(order_id, "processing", note="pending at supplier")
        await check_supplier_order(bot, order_id)
        return

    nothing_sent = not any(item.get("refs") for item in items)
    wrong_account = any(e.code in WRONG_ACCOUNT_CODES for e in errors)
    if nothing_sent and wrong_account:  # customer's typo: give the money back right away
        await db.set_order_status(order_id, "processing", note="wrong account")
        if await refund_order(bot, order_id, notify=False):
            key = "order_wrong_clan" if any(e.code == "invalid_clan_id" for e in errors) else "order_wrong_account"
            await notify_user(bot, order["user_id"], key, code=code, uid=order["game_uid"])
        return

    if nothing_sent and any(e.code == "clan_busy" for e in errors):  # bots already work for this guild
        await db.set_order_status(order_id, "processing", note="clan busy")
        if await refund_order(bot, order_id, notify=False):
            await notify_user(bot, order["user_id"], "order_clan_busy", code=code, uid=order["game_uid"])
        return

    if any(e.code == "insufficient_balance" for e in errors):  # not the buyer's problem: wait for top-up
        global _low_balance_alerted
        await db.set_order_status(order_id, "processing", note=WAITING_BALANCE_NOTE)
        if not _low_balance_alerted:
            _low_balance_alerted = True
            await notify_admins(bot, f"💸 <b>Баланси {supplier.short} кам аст!</b>\n\nФармоишҳо бекор намешаванд — онҳо дар навбат "
                                     "меистанд ва баъди пур кардани баланс худкор бо тартиб фиристода мешаванд.\n"
                                     f"Аввалин: <code>{code}</code> · {order['title']}")
        return

    reason = "; ".join(e.message for e in errors if e.message)
    await db.set_order_status(order_id, "processing", note=reason[:300])
    user = await db.get_user(order["user_id"])
    head = "🛍 <b>Фармоиш барои иҷрои дастӣ</b>"
    await notify_admins(
        bot,
        f"{head} <code>{code}</code>\n\n👤 {user_link(user)}\n📦 {order['title']}\n"
        f"🎮 {', '.join(f'{k}: <code>{v}</code>' for k, v in fields.items())}\n💰 {money(order['amount'])}"
        + (f"\n\n⚠️ {reason}" if reason and supplier.enabled else ""),
        admin_order_kb(order_id), ref=f"ord:{order_id}",
    )


async def check_supplier_order(bot: Bot, order_id: int):
    """Asks the supplier about every unit of a processing order; completes it when all are delivered."""
    order = await db.get_order(order_id)
    if not order or order["status"] != "processing":
        return
    items = json.loads(order["items"])
    if not all(len(i.get("refs", [])) >= i["qty"] for i in items):
        return
    failed, pending, codes = [], False, []
    for item in items:
        for ref in list(item["refs"]):
            r = await supplier.check(ref)
            if r.status == "failed":
                failed.append(f"{item['title']}: {r.message or 'failed'}")
                item["refs"].remove(ref)  # money is back on the supplier balance; retry orders it again
            elif r.status == "pending":
                pending = True
            elif r.delivery:
                codes += [str(c) for c in r.delivery]
    await db.update_order_items(order_id, items)
    if failed:
        await db.set_order_status(order_id, "processing", note="supplier failed")
        user = await db.get_user(order["user_id"])
        await notify_admins(bot, f"⚠️ {supplier.short} фармоиши <code>{order_code(order_id)}</code>-ро иҷро накард\n"
                                 f"👤 {user_link(user)}\n📦 {order['title']}\n🎮 <code>{order['game_uid']}</code>\n\n"
                                 + "\n".join(failed), admin_order_kb(order_id), ref=f"ord:{order_id}")
    elif not pending:
        await complete_order(bot, order_id, codes)


def admin_order_kb(order_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="✅ Иҷро шуд", callback_data=f"ord:done:{order_id}", style="success"),
        InlineKeyboardButton(text="🔁 API", callback_data=f"ord:retry:{order_id}"),
        InlineKeyboardButton(text="↩️ Бозгашт", callback_data=f"ord:refund:{order_id}", style="danger"),
    ]])


async def complete_order(bot: Bot, order_id: int, codes: list[str] | None = None, admin_id: int | None = None) -> bool:
    if not await db.set_order_status(order_id, "done", only_from="processing", note="", handled_by=admin_id):
        return False
    order = await db.get_order(order_id)
    await close_admin_copies(bot, f"ord:{order_id}", f"✅ <b>Иҷро кард:</b> {await admin_name(admin_id)}")
    await db.add_spent(order["user_id"], order["amount"])
    buyer = await db.get_user(order["user_id"])
    await send_order_receipt(bot, order, buyer)
    await notify_admins(bot, f"✅ <b>Фармоиш иҷро шуд</b> <code>{order_code(order_id)}</code>\n\n"
                             f"📦 {order['title']}\n🎮 ID: <code>{order['game_uid']}</code>\n"
                             f"💰 {money(order['amount'])}\n👤 {user_link(buyer) if buyer else order['user_id']}")
    if codes:  # gift cards / keys
        await notify_user(bot, order["user_id"], "order_codes",
                          codes="\n".join(f"<code>{c}</code>" for c in codes[:50]))
    user = await db.get_user(order["user_id"])
    if user and user["ref_by"] and config.referral_percent > 0:
        bonus = round(order["amount"] * config.referral_percent / 100, 2)
        if bonus > 0 and await db.change_balance(user["ref_by"], bonus, "referral", order_code(order_id)):
            await db.add_ref_earned(user["ref_by"], bonus)
            await notify_user(bot, user["ref_by"], "ref_bonus", amount=money(bonus))
    return True


async def _account_nick(order: dict, items: list[dict]) -> str:
    sku = next((it.get("sku") for it in items if it.get("sku")), "")
    if not (supplier.enabled and sku):
        return ""
    try:
        fields = json.loads(order.get("fields") or "{}") or {"uid": order["game_uid"]}
        return (await supplier.check_account(sku, fields)).get("player_name") or ""
    except Exception:
        return ""


async def send_order_receipt(bot: Bot, order: dict, buyer: dict | None):
    """'Order done' message to the buyer, as a receipt picture in the shop's colors when Pillow is available."""
    lang, currency = (buyer["lang"], buyer["currency"]) if buyer else ("tj", "TJS")
    code = order_code(order["id"])
    text = t(lang, "order_done", code=code, title=order["title"], uid=order["game_uid"])
    await db.notify(order["user_id"], text)
    items = json.loads(order["items"])
    product = await get_product(items[0]["product_id"]) if items else None
    game = order["title"].rsplit(" (", 1)[1].rstrip(")") if order["title"].endswith(")") else ""
    pm = config.method(order["method"])
    name = " ".join(x for x in ((buyer or {}).get("first_name"), f"@{buyer['username']}" if buyer and buyer.get("username")
                                else "") if x) or str(order["user_id"])
    picture = receipt.safe_render({
        "shop": config.shop_name, "code": code, "ts": receipt.stamp(order["updated_at"], config.timezone),
        "buyer": name, "product": items[0]["title"] if len(items) == 1 else order["title"], "game": game,
        "uid": order["game_uid"], "nick": await _account_nick(order, items),
        "method": pm.title if pm else receipt.LABELS.get(lang, receipt.LABELS["tj"])["balance"],
        "amount": money(order["amount"], currency), "image": (product or {}).get("image", ""),
    }, lang)
    if picture:
        try:
            return await bot.send_photo(order["user_id"], BufferedInputFile(picture, f"{code}.jpg"), caption=text)
        except Exception as e:
            log.warning("receipt photo to %s failed: %s", order["user_id"], e)
    await safe_send(bot, order["user_id"], text)


async def refund_order(bot: Bot, order_id: int, notify: bool = True, admin_id: int | None = None) -> bool:
    order = await db.get_order(order_id)
    if not order or not await db.set_order_status(order_id, "cancelled", only_from="processing", handled_by=admin_id):
        return False
    await close_admin_copies(bot, f"ord:{order_id}", f"↩️ <b>Пулро баргардонд:</b> {await admin_name(admin_id)}")
    await db.change_balance(order["user_id"], order["amount"], "refund", order_code(order_id))
    if notify:
        await notify_user(bot, order["user_id"], "order_refunded", code=order_code(order_id),
                          amount=money(order["amount"]))
    return True


async def supplier_poller(bot: Bot):
    """Finishes orders the supplier accepted as 'processing' (docs: poll every 5-10 s)."""
    while True:
        await asyncio.sleep(10)
        if not supplier.enabled:
            continue
        try:
            for order in await db.orders_by_status("processing", limit=50):
                if order["note"] == "pending at supplier":
                    await check_supplier_order(bot, order["id"])
        except Exception:
            log.exception("supplier poller")


# ---------------------------------------------------------------- top-ups
MAX_IN_REVIEW = 1  # a new request only after the admin accepted or rejected the previous receipt
MAX_REQUESTS = 6  # payment requests one customer may open per 10 minutes


async def check_request_limits(user: dict):
    """Stops one customer from flooding admins: a new payment request is refused while too many of their
    receipts are still unchecked, or when they open requests too fast."""
    lang = user.get("lang") or "tj"
    if user["id"] in config.admin_ids:
        return
    if await db.count_topups(user["id"], "review") >= MAX_IN_REVIEW:
        pending = await db.review_topup(user["id"])
        raise ShopError(t(lang, "receipt_in_review", code=topup_code(pending["id"])))
    if await db.count_topups(user["id"], since=int(time.time()) - 600) >= MAX_REQUESTS:
        raise ShopError(t(lang, "too_many_requests"))


async def create_topup(bot: Bot, user: dict, base_amount: float, method: str, order_id: int | None = None) -> dict:
    if user.get("banned"):
        raise ShopError("⛔")
    pm = config.method(method)
    if not pm:
        raise ShopError("Тарзи пардохт нодуруст")
    if not 1 <= base_amount <= 50000:
        raise ShopError("Маблағ нодуруст")
    if order_id is None and base_amount not in config.topup_amounts:
        raise ShopError("Танҳо ин маблағҳо дастрасанд")
    if order_id is None:
        await check_request_limits(user)
    old = await db.waiting_topup(user["id"])
    if old:  # one open request at a time
        await cancel_topup(bot, old["id"], silent=True)
    auto = method == "dc" and dcpay_mod.enabled()
    if auto:  # DCPay adds its own dirams (50.01) and matches the payment by them
        amount = round(base_amount, 2)
    else:
        amount = await db.unique_amount(base_amount) if config.unique_cents else round(base_amount, 2)
    topup_id = await db.create_topup(user["id"], amount, method, order_id)
    if auto and not await attach_dcpay_invoice(bot, topup_id, user):
        if not pm.card.strip():  # no card of our own to fall back to
            await db.set_topup_status(topup_id, "cancelled", ("waiting",))
            if order_id:
                await db.set_order_status(order_id, "cancelled", only_from="unpaid")
            raise ShopError(t(user.get("lang"), "dcpay_unavailable"))
    await send_payment_message(bot, user, topup_id)
    topup = await db.get_topup(topup_id)
    return {"code": topup_code(topup_id), "amount": topup["dcpay_amount"] or amount,
            "pay_url": payment_link(config.method(method), topup)}


_dcpay_alerts: dict[str, float] = {}


async def attach_dcpay_invoice(bot: Bot, topup_id: int, user: dict) -> bool:
    """Creates the DCPay invoice for a Dushanbe City request. False: DCPay can't take it now (the request
    then works the old way: our card + receipt checked by admins)."""
    code = topup_code(topup_id)
    topup = await db.get_topup(topup_id)
    try:
        invoice = await dcpay.create_invoice(topup["amount"], code, f"{config.shop_name} {code}",
                                             {"topup_id": topup_id, "user_id": user["id"]}, lifetime_minutes=60)
        await db.set_topup_dcpay(topup_id, invoice)
        return True
    except DCPayError as e:
        log.warning("DCPay invoice for %s: %s (%s)", code, e, e.code)
        if e.code == "no_free_amount":
            raise ShopError(t(user.get("lang"), "dcpay_busy"))
        if (e.code in ADMIN_ERRORS or e.status in (401, 402, 403)) and time.time() - _dcpay_alerts.get(e.code, 0) > 3600:
            _dcpay_alerts[e.code] = time.time()
            await notify_admins(bot, f"⚠️ <b>DCPay кор намекунад</b>: <code>{e.code or e.status}</code> — {e}\n"
                                     "Пардохтҳои Душанбе Сити ҳоло бо чек (дастӣ) қабул мешаванд.")
        return False
    except Exception:
        log.exception("DCPay invoice for %s", code)
        return False


def payment_link(pm, topup: dict) -> str:
    """Button link for paying a request: Dushanbe City gets a pay.dc.tj link with the card and exact amount
    filled in; other methods use the link an admin set in /panel, if any."""
    if topup.get("dcpay_pay_url"):  # DCPay page: amount, card, copy buttons, timer, receipt upload
        return topup["dcpay_pay_url"]
    if pm.id == "dc":
        link = config.dc_pay_link(pm.card, topup["amount"], f"{config.shop_name} {topup_code(topup['id'])}")
        if link:
            return link
    return pm.pay_url


async def send_payment_message(bot: Bot, user: dict, topup_id: int):
    topup = await db.get_topup(topup_id)
    pm = any_method(topup["method"])
    lang = user["lang"]
    amount = money(topup["amount"])
    if pm.currency == "RUB":
        amount = f"{money(topup['amount'], 'RUB')} ({amount})"
    order_line = ""
    if topup["order_id"]:
        order = await db.get_order(topup["order_id"])
        order_line = t(lang, "pay_order_line", title=order["title"], uid=order["game_uid"])
    rows = []
    if topup.get("dcpay_invoice_id"):  # exact amount with dirams: that's how DCPay recognises the payment
        exact = f"{topup['dcpay_amount']:.2f}"
        text = t(lang, "pay_request_auto", code=topup_code(topup_id), order_line=order_line, amount=exact,
                 card=topup["dcpay_card"])
        rows.append([InlineKeyboardButton(text=t(lang, "btn_copy_amount"), copy_text=CopyTextButton(text=exact)),
                     InlineKeyboardButton(text=t(lang, "btn_copy_card"),
                                          copy_text=CopyTextButton(text=re.sub(r"\D", "", topup["dcpay_card"])))])
    else:
        text = t(lang, "pay_request", code=topup_code(topup_id), order_line=order_line, amount=amount,
                 method=pm.title, card_label=pm.card_label, card=pm.card)
    link = payment_link(pm, topup)
    if link:
        rows.append([InlineKeyboardButton(text=t(lang, "btn_pay"), url=link, style="success")])
    rows.append([InlineKeyboardButton(text=t(lang, "btn_cancel_topup"), callback_data=f"top:cancel:{topup_id}",
                                      style="danger")])
    await safe_send(bot, user["id"], text, reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))


async def cancel_topup(bot: Bot, topup_id: int, silent: bool = False) -> bool:
    topup = await db.get_topup(topup_id)
    if not topup or not await db.set_topup_status(topup_id, "cancelled", ("waiting",)):
        return False
    if topup.get("dcpay_invoice_id") and topup.get("dcpay_status") == "open":
        asyncio.create_task(_cancel_invoice(topup))
    if topup["order_id"]:
        await db.set_order_status(topup["order_id"], "cancelled", only_from="unpaid")
    if not silent:
        await notify_user(bot, topup["user_id"], "topup_cancelled", code=topup_code(topup_id))
    return True


def any_method(method_id: str):
    """Payment method by id, even if an admin switched it off after the request was created."""
    return next((m for m in config.all_payment_methods if m.id == method_id), None)


REJECT_REASONS = {  # code -> {lang: text}; the admin sees Tajik, the customer their own language
    "amount": {"tj": "Маблағ нодуруст", "ru": "Неверная сумма"},
    "notfound": {"tj": "Пардохт ёфт нашуд", "ru": "Платёж не найден"},
    "fake": {"tj": "Чеки қалбакӣ", "ru": "Поддельный чек"},
    "unreadable": {"tj": "Чек хонда намешавад", "ru": "Чек не читается"},
    "old": {"tj": "Чеки кӯҳна / такрорӣ", "ru": "Старый / повторный чек"},
}


def receipt_kb(topup_id: int) -> InlineKeyboardMarkup:
    b = InlineKeyboardButton
    return InlineKeyboardMarkup(inline_keyboard=[
        [b(text="✅ Тасдиқ", callback_data=f"top:ok:{topup_id}", style="success"),
         b(text="❌ Рад", callback_data=f"top:no:{topup_id}", style="danger")],
        [b(text="✏️ Маблағи дигар", callback_data=f"top:amt:{topup_id}")],
    ])


def reject_kb(topup_id: int) -> InlineKeyboardMarkup:
    b = InlineKeyboardButton
    rows = [[b(text=titles["tj"], callback_data=f"top:rs:{topup_id}:{code}")] for code, titles in REJECT_REASONS.items()]
    rows.append([b(text="✍️ Сабаби дигар", callback_data=f"top:rs:{topup_id}:custom")])
    rows.append([b(text="⬅️ Бозгашт", callback_data=f"top:back:{topup_id}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def receipt_caption(topup: dict) -> str:
    user = await db.get_user(topup["user_id"])
    pm = any_method(topup["method"])
    order_line = ""
    if topup["order_id"]:
        order = await db.get_order(topup["order_id"])
        order_line = f"\n🛍 {order['title']}\n🎮 ID: <code>{order['game_uid']}</code>"
    rub = f" ≈ {money(topup['amount'], 'RUB')}" if pm and pm.currency == "RUB" else ""
    text = (f"🧾 <b>Чек</b> <code>{topup_code(topup['id'])}</code>\n\n👤 {user_link(user)}\n"
            f"💰 <b>{money(topup['amount'])}</b>{rub}\n🏦 {pm.title if pm else topup['method']}{order_line}")
    if topup.get("receipt_unique_id"):
        dups = await db.receipt_duplicates(topup["receipt_unique_id"], topup["id"])
        if dups:
            refs = ", ".join(f"{topup_code(d['id'])} ({d['status']})" for d in dups[:5])
            text += f"\n\n⚠️ <b>ДИҚҚАТ: ин чек пештар фиристода шуда буд!</b>\n{refs}"
    return text


class DuplicateReceipt(Exception):
    def __init__(self, code: str):
        self.code = code


async def submit_receipt(bot: Bot, user: dict, file_id: str, unique_id: str | None = None) -> dict | None:
    """Attaches the photo to the customer's open request and sends it to admins. The very same picture already
    sent for another request (checked or still waiting) is refused and never reaches admins again."""
    topup = await db.waiting_topup(user["id"])
    if topup and unique_id:
        used = [d for d in await db.receipt_duplicates(unique_id, topup["id"]) if d["status"] in ("review", "approved")]
        if used:
            raise DuplicateReceipt(topup_code(used[0]["id"]))
    if not topup or not await db.set_topup_status(topup["id"], "review", ("waiting",), receipt_file_id=file_id,
                                                  receipt_unique_id=unique_id):
        return None
    topup = await db.get_topup(topup["id"])
    await notify_admins(bot, await receipt_caption(topup), receipt_kb(topup["id"]), photo=file_id, ref=f"top:{topup['id']}")
    if topup.get("dcpay_invoice_id") and topup.get("dcpay_status") == "open":  # DCPay seller can confirm it too
        asyncio.create_task(_forward_receipt(bot, topup, file_id))
    return topup


async def approve_topup(bot: Bot, topup_id: int, amount: float | None = None, admin_id: int | None = None,
                        only_from: tuple[str, ...] = ("waiting", "review")) -> bool:
    if amount is not None and amount <= 0:
        return False
    if not await db.set_topup_status(topup_id, "approved", only_from, handled_by=admin_id,
                                     amount=round(amount, 2) if amount is not None else None):
        return False
    topup = await db.get_topup(topup_id)
    await close_admin_copies(bot, f"top:{topup_id}", f"✅ <b>Қабул кард:</b> {await admin_name(admin_id)}"
                             + (f" · маблағ {money(topup['amount'])}" if amount is not None else ""))
    await db.change_balance(topup["user_id"], topup["amount"], "topup", topup_code(topup_id))
    await notify_user(bot, topup["user_id"], "topup_approved", amount=money(topup["amount"]), code=topup_code(topup_id))
    if topup["order_id"] and not await pay_order_from_balance(bot, topup["order_id"]):
        order = await db.get_order(topup["order_id"])
        if order and await db.set_order_status(order["id"], "cancelled", only_from="unpaid", note="underpaid"):
            await notify_user(bot, topup["user_id"], "order_underpaid", code=order_code(order["id"]),
                              need=money(order["amount"]))
    return True


async def reject_topup(bot: Bot, topup_id: int, reason: str = "", admin_id: int | None = None) -> bool:
    """`reason` is a REJECT_REASONS code or the admin's own text."""
    topup = await db.get_topup(topup_id)
    if not topup:
        return False
    user = await db.get_user(topup["user_id"])
    lang = user["lang"] if user else "tj"
    reason_text = REJECT_REASONS[reason].get(lang, REJECT_REASONS[reason]["tj"]) if reason in REJECT_REASONS else reason
    if not await db.set_topup_status(topup_id, "rejected", ("waiting", "review"), reject_reason=reason_text or None,
                                     handled_by=admin_id):
        return False
    await close_admin_copies(bot, f"top:{topup_id}", f"❌ <b>Рад кард:</b> {await admin_name(admin_id)}"
                             + (f" — {reason_text}" if reason_text else ""))
    if topup["order_id"]:
        await db.set_order_status(topup["order_id"], "cancelled", only_from="unpaid")
    text = t(lang, "topup_rejected", code=topup_code(topup_id))
    if reason_text:
        text += "\n\n" + t(lang, "reject_reason", reason=reason_text)
    await db.notify(topup["user_id"], text)
    await safe_send(bot, topup["user_id"], text)
    return True


async def receipt_reminder(bot: Bot):
    """Reminds admins about receipts waiting too long: after 10 and again after 30 minutes."""
    while True:
        await asyncio.sleep(60)
        try:
            for level, age in ((2, 1800), (1, 600)):  # oldest first: one reminder per receipt per tick
                for topup in await db.topups_to_remind(age, level):
                    await db.mark_reminded(topup["id"], level)
                    minutes = age // 60
                    await notify_admins(bot, f"⏰ <b>Чек {minutes}+ дақиқа интизор аст!</b>\n\n" + await receipt_caption(topup),
                                        receipt_kb(topup["id"]), photo=topup["receipt_file_id"], ref=f"top:{topup['id']}")
        except Exception:
            log.exception("receipt reminder")


# ---------------------------------------------------------------- DCPay (automatic Dushanbe City payments)
async def _cancel_invoice(topup: dict):
    try:
        await dcpay.cancel_invoice(topup["dcpay_invoice_id"])
        await db.set_dcpay_status(topup["id"], "cancelled")
    except Exception as e:  # already paid / expired at DCPay: the webhook or poller sorts it out
        log.info("DCPay cancel %s: %s", topup["dcpay_invoice_id"], e)


async def _forward_receipt(bot: Bot, topup: dict, file_id: str):
    try:
        buf = await bot.download(file_id)
        await dcpay.send_receipt(topup["dcpay_invoice_id"], buf.read(), f"{topup_code(topup['id'])}.jpg", "image/jpeg")
    except Exception as e:  # 409 already paid, 429 too many receipts: admins still have the photo
        log.info("DCPay receipt for %s: %s", topup_code(topup["id"]), e)


async def _topup_for_invoice(invoice: dict) -> dict | None:
    topup = await db.topup_by_invoice(int(invoice.get("id") or 0)) if invoice.get("id") else None
    if not topup:
        m = re.fullmatch(r"TOP-(\d+)", str(invoice.get("order_id") or ""))
        topup = await db.get_topup(int(m.group(1)) - 2600) if m else None
        if topup and topup.get("dcpay_invoice_id") not in (None, invoice.get("id")):
            topup = None  # same code, different invoice: not ours
    return topup


async def dcpay_invoice_update(bot: Bot, invoice: dict, event: str = "") -> str:
    """Applies a DCPay invoice state (from the webhook or from polling). Safe to call many times."""
    status = (event.removeprefix("invoice.") or str(invoice.get("status", ""))).lower()
    topup = await _topup_for_invoice(invoice)
    if not topup:
        return "unknown invoice"
    if status == "paid":
        # money really arrived: credit it even if the customer had cancelled the request in the meantime
        done = await approve_topup(bot, topup["id"], admin_id=None, only_from=("waiting", "review", "cancelled"))
        await db.set_dcpay_status(topup["id"], "paid")
        if done:
            log.info("DCPay: %s paid", topup_code(topup["id"]))
        return "paid" if done else "already handled"
    if status in ("expired", "cancelled"):
        await db.set_dcpay_status(topup["id"], status)
        if status == "expired" and topup["status"] == "waiting" and await cancel_topup(bot, topup["id"], silent=True):
            await notify_user(bot, topup["user_id"], "dcpay_expired", code=topup_code(topup["id"]))
        return status
    return "ignored"


async def dcpay_poller(bot: Bot):
    """Backup for the webhook (e.g. while the server address changes): asks DCPay about open invoices
    from our server every 15 seconds. The webhook stays the main signal."""
    while True:
        await asyncio.sleep(15)
        if not dcpay_mod.enabled():
            continue
        try:
            for topup in await db.open_dcpay_topups():
                try:
                    invoice = await dcpay.get_invoice(topup["dcpay_invoice_id"])
                except DCPayError as e:
                    if e.status == 404:
                        await db.set_dcpay_status(topup["id"], "missing")
                    continue
                if str(invoice.get("status")) != "open":
                    await dcpay_invoice_update(bot, invoice)
        except Exception:
            log.exception("dcpay poller")


def _find_key(obj, key: str, depth: int = 0):
    if depth > 4:
        return None
    if isinstance(obj, dict):
        if isinstance(obj.get(key), str):
            return obj[key]
        for v in obj.values():
            found = _find_key(v, key, depth + 1)
            if found:
                return found
    return None


async def register_dcpay_webhook() -> str:
    """Points DCPay at this server's https address and keeps the secret it returns (for signatures)."""
    if not dcpay_mod.enabled() or not config.webapp_url.startswith("https://"):
        return "skip"
    try:
        res = await dcpay.set_webhook(config.webapp_url + "/dcpay/webhook")
    except Exception as e:
        log.warning("DCPay webhook registration: %s", e)
        return f"error: {e}"
    secret = _find_key(res, "secret")
    if secret:
        await db.set_setting("dcpay_webhook_secret", secret)
    log.info("DCPay webhook -> %s/dcpay/webhook", config.webapp_url)
    return "ok"
