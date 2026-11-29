"""Payment bot handlers: plan -> QR (edited in place), live countdown, automatic 'paid' detection."""
import asyncio
import logging
import re
import secrets
from datetime import datetime, timezone

from telegram import CopyTextButton, InlineKeyboardMarkup, InputMediaPhoto, Update
from telegram.error import TelegramError
from telegram.ext import (Application, CallbackQueryHandler, CommandHandler, ContextTypes,
                          MessageHandler, filters)

import db
from config import (ADMIN_IDS, BOT_TOKEN, ORDER_VALIDITY_MINUTES, PAYEE_NAME, PAYMENT_MODE,
                    PLANS, POLL_INTERVAL_SECONDS, POLL_QR, SUPPORT_USERNAME, UPI_ID)
from qrcrop import crop_qr
from service import IST, complete_order, handle_razorpay_credit, remove_qr_message
from style import bar, button, esc, panel, row, sc, status_panel
from upi import build_upi_url, fmt_amount, make_qr_png

if PAYMENT_MODE == "razorpay":
    import razorpay_client as rzp

log = logging.getLogger(__name__)
UTR_RE = re.compile(r"^\s*(\d{12})\s*$")
EDIT_EVERY_SECONDS = 30          # how often the countdown on the QR message refreshes
_tick_lock = asyncio.Lock()
_poll_lock = asyncio.Lock()
_buying: set[int] = set()        # users whose QR is being generated right now (blocks double taps)


# ====================== plans / status ======================
def plans_keyboard() -> InlineKeyboardMarkup:
    rows = [[button(f"⚡ {p.name} · ₹{p.price_inr} · {p.days}d" + (" ⭐" if p.badge else ""),
                    style="success" if p.badge else "primary",   # green = best value
                    callback_data=f"buy:{p.key}")]
            for p in PLANS.values()]
    return InlineKeyboardMarkup(rows)


def plans_text(notice: str = "") -> str:
    lines = [f"▸ <b>{esc(p.name)}</b> · ₹{p.price_inr} · {p.days} Days"
             + (f"  {esc(p.badge)}" if p.badge else "") for p in PLANS.values()]
    return "\n".join(filter(None, [
        notice, "<b>Choose your plan</b>", "", *lines, "",
        "📌 <i>If you already have a plan, buying again will extend it automatically</i>",
        "✅ Plan activates automatically after payment."]))


async def start(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text(plans_text(), parse_mode="HTML", reply_markup=plans_keyboard())


async def status(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    user = await db.get_user(update.effective_user.id)
    now = datetime.now(timezone.utc)
    if user and user["expires_at"] > now:
        await update.message.reply_text(status_panel(user, now, IST), parse_mode="HTML")
    else:
        await update.message.reply_text(
            panel("no active plan", f"<i>{sc('use /start to subscribe')}</i>"), parse_mode="HTML")


def support_text(order: dict | None = None) -> str:
    who = f"@{esc(SUPPORT_USERNAME)}" if SUPPORT_USERNAME else "the admin"
    ref = f"\nYour Order ID: <code>{order['order_id']}</code>" if order else ""
    return (f"<b>Payment support</b>\n\nIf the QR didn't work or your plan wasn't activated, contact {who} "
            f"and send your payment proof (screenshot + UTR number){ref}\n\n"
            f"<i>Don't pay twice: tap \"Check Payment Status\" first.</i>")


async def cmd_paysupport(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    order = await db.latest_unpaid_order(update.effective_user.id)
    await update.message.reply_text(support_text(order), parse_mode="HTML")


# ====================== QR message (caption + buttons) ======================
def _mmss(seconds: float) -> str:
    seconds = max(0, int(seconds))
    return f"{seconds // 60:02d}:{seconds % 60:02d}"


def order_caption(order: dict, plan, remaining: float) -> str:
    total = max((order["expires_at"] - order["created_at"]).total_seconds(), 1)
    minutes = round(total / 60)
    uid, name = order["telegram_id"], order.get("user_name") or "User"
    amount_label = "Pay exactly" if order["mode"] == "upi_sms" else "Amount"
    lines = [
        f"<b>User:</b> <a href=\"tg://user?id={uid}\">{esc(name)}</a> (<code>{uid}</code>)",
        f"<b>{amount_label}:</b> ₹{fmt_amount(order['amount_paise'])}",
        f"<b>Duration:</b> {plan.days} Days",
        f"<b>Plan Name:</b> {esc(plan.name)}",
        f"<b>Time Left:</b> {_mmss(remaining)}  {bar(remaining, total)}",
    ]
    if order["mode"] == "upi_sms":
        lines.append(f"<b>UPI ID:</b> <code>{esc(UPI_ID)}</code>")
    lines += [
        "",
        "📌 <i>If you already have a plan, buying again will extend it automatically</i>",
        "",
        f"⚠️ <i>Please pay within {minutes} minutes.</i>",
        "⌛ <i>After that, the QR code will expire and won't work.</i>",
        "",
        "✅ Plan activates automatically after payment.",
        "If not, tap \"Check Payment Status\". Still stuck? Contact /paysupport",
        f"<blockquote>🔗 {esc(plan.name)} · {plan.days} days · Link Bot access</blockquote>",
    ]
    return "\n".join(lines)


def order_keyboard(order: dict) -> InlineKeyboardMarkup:
    rows = []
    if order["mode"] == "upi_sms":
        amount = fmt_amount(order["amount_paise"])
        rows.append([button(f"📋 Copy amount ₹{amount}", style="success", copy_text=CopyTextButton(text=amount))])
        rows.append([button("📋 Copy UPI ID", style="primary", copy_text=CopyTextButton(text=UPI_ID))])
    rows.append([button("✅ Check Payment Status", style="primary", callback_data=f"paid:{order['order_id']}")])
    rows.append([button("💳 Pay Manually (If Failed)", callback_data=f"manual:{order['order_id']}")])
    rows.append([button("✖ Cancel", style="danger", callback_data=f"cancel:{order['order_id']}")])
    return InlineKeyboardMarkup(rows)


async def _edit_caption(bot, order: dict, caption: str, keyboard=None) -> None:
    try:
        await bot.edit_message_caption(chat_id=order["chat_id"], message_id=order["message_id"],
                                       caption=caption, parse_mode="HTML", reply_markup=keyboard)
    except TelegramError as exc:   # 'message is not modified', message deleted by user, ...
        log.debug("caption edit skipped: %s", exc)


# ====================== buying: plan message -> "Generating QR" -> QR (same message) ======================
async def on_buy(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    plan = PLANS.get(query.data.split(":", 1)[1])
    uid = query.from_user.id
    if plan is None:
        await query.answer()
        return
    if uid in _buying:                                   # second tap while the first is still running
        await query.answer("Generating your QR, please wait…")
        return
    _buying.add(uid)
    try:
        await query.answer()
        # 1) the plan buttons disappear at once (the edit drops the keyboard): nothing left to tap twice
        try:
            await query.edit_message_text(
                f"⏳ <b>Generating QR…</b>\n\n<b>Plan Name:</b> {esc(plan.name)}\n"
                f"<b>Amount:</b> ₹{plan.price_inr}\n\n<i>Please wait a moment.</i>", parse_mode="HTML")
        except TelegramError:
            pass
        await _make_and_show_qr(query, ctx, plan)
    finally:
        _buying.discard(uid)


async def _make_and_show_qr(query, ctx, plan) -> None:
    uid = query.from_user.id
    chat_id, message_id = query.message.chat_id, query.message.message_id

    # one live order per user: close the previous QR so it can't be paid anymore
    for old in await db.supersede_pending(uid):
        if old.get("rzp_qr_id"):
            await rzp.close_qr(old["rzp_qr_id"])
        if old.get("message_id") != message_id:
            await remove_qr_message(ctx.bot, old)        # old QR disappears

    photo, order = None, None
    try:
        if PAYMENT_MODE == "razorpay":
            order_id = secrets.token_hex(4)
            qr = await rzp.create_qr(plan, uid, order_id, ORDER_VALIDITY_MINUTES)
            order = await db.create_order(uid, plan, ORDER_VALIDITY_MINUTES, "razorpay",
                                          order_id=order_id, rzp_qr_id=qr["id"],
                                          user_name=query.from_user.full_name)
            img = await rzp.fetch_image(qr["image_url"])
            # Razorpay's picture has logos, text and the account name around the QR: send only the QR
            photo = (crop_qr(img) if img else None) or img or qr["image_url"]
        else:
            order = await db.create_order(uid, plan, ORDER_VALIDITY_MINUTES, "upi_sms",
                                          user_name=query.from_user.full_name)
            if order is not None:
                photo = make_qr_png(build_upi_url(UPI_ID, PAYEE_NAME, order["amount_paise"],
                                                  f"{plan.name} {order['order_id']}"))
    except Exception:
        log.exception("could not create the order/QR")
        order = None
        notice = "⚠️ <b>Couldn't generate the QR.</b> Please try again.\n\n"
    else:
        notice = "⚠️ <b>Too many open orders right now.</b> Try again in a minute.\n\n"

    if order is None:   # give the plan buttons back so the user can retry
        try:
            await query.edit_message_text(plans_text(notice), parse_mode="HTML",
                                          reply_markup=plans_keyboard())
        except TelegramError:
            pass
        return

    remaining = (order["expires_at"] - datetime.now(timezone.utc)).total_seconds()
    caption, keyboard = order_caption(order, plan, remaining), order_keyboard(order)
    try:
        # the SAME message turns into the QR (text -> photo)
        await query.edit_message_media(media=InputMediaPhoto(media=photo, caption=caption, parse_mode="HTML"),
                                       reply_markup=keyboard)
    except TelegramError:
        log.warning("could not turn the message into the QR photo, sending a new one")
        try:
            await query.message.delete()
        except TelegramError:
            pass
        try:
            msg = await ctx.bot.send_photo(chat_id=chat_id, photo=photo, caption=caption,
                                           parse_mode="HTML", reply_markup=keyboard)
            message_id = msg.message_id
        except TelegramError:
            log.exception("could not send QR")
            await ctx.bot.send_message(chat_id=chat_id, parse_mode="HTML",
                                       text=plans_text("⚠️ <b>Couldn't send the QR.</b> Please try again.\n\n"),
                                       reply_markup=plans_keyboard())
            return
    await db.set_order_message(order["order_id"], chat_id, message_id)


async def on_cancel(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    order = await db.cancel_order(query.data.split(":", 1)[1], query.from_user.id)
    if not order:
        await query.answer("Nothing to cancel.", show_alert=True)
        return
    await query.answer("Cancelled")
    if order.get("rzp_qr_id"):
        await rzp.close_qr(order["rzp_qr_id"])
    await remove_qr_message(ctx.bot, order)   # QR disappears
    await ctx.bot.send_message(chat_id=order["telegram_id"], parse_mode="HTML",
                               text="✖ <b>Order cancelled.</b>\nUse /start to begin again.")


async def on_manual(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """'Pay Manually (If Failed)': send support instructions and alert the admins."""
    query = update.callback_query
    order = await db.get_order(query.data.split(":", 1)[1])
    if not order or order["telegram_id"] != query.from_user.id:
        await query.answer("Order not found.", show_alert=True)
        return
    await query.answer()
    await ctx.bot.send_message(chat_id=order["telegram_id"], text=support_text(order), parse_mode="HTML")
    for admin_id in ADMIN_IDS:
        try:
            await ctx.bot.send_message(
                admin_id, f"🛟 Manual payment request\nUser: {order['telegram_id']} ({order.get('user_name', '')})\n"
                          f"Order: {order['order_id']} · plan {order['plan']} · ₹{fmt_amount(order['amount_paise'])}\n"
                          f"After you verify the payment: /grant {order['telegram_id']} {order['plan']}")
        except TelegramError:
            pass


# ====================== payment detection ======================
async def _poll_razorpay(bot, order: dict) -> bool:
    """Ask Razorpay if this QR was paid. True if the order is now paid (by us or the webhook)."""
    qr_id = order["rzp_qr_id"]
    try:
        items = await rzp.fetch_qr_payments(qr_id)
    except rzp.RazorpayError as exc:
        log.warning("poll %s: Razorpay request failed: %s", qr_id, exc)
        return False
    except Exception:
        log.exception("poll %s: unexpected error while asking Razorpay", qr_id)
        return False
    if not items:
        log.debug("poll %s: no payments yet", qr_id)
        return False
    paid = next((p for p in items if p.get("status") == "captured"), None)
    if paid is None:   # something arrived but isn't 'captured' (yet): show what Razorpay says
        log.info("poll %s: payments found but none captured, statuses=%s", qr_id,
                 [p.get("status") for p in items])
        return False
    log.info("poll %s: payment %s captured (%s paise)", qr_id, paid.get("id"), paid.get("amount"))
    result = await handle_razorpay_credit(bot, qr_id=qr_id, payment_id=paid["id"],
                                          amount_paise=paid["amount"])
    log.info("poll %s: result=%s", qr_id, result)
    return result in ("activated", "duplicate")


async def on_paid(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """'Check Payment Status' button."""
    query = update.callback_query
    order = await db.get_order(query.data.split(":", 1)[1])
    if not order or order["telegram_id"] != query.from_user.id:
        await query.answer("Order not found.", show_alert=True)
        return
    if order["status"] == "paid":
        await query.answer("Already activated ✅", show_alert=True)
        return

    if order["mode"] == "razorpay":
        if await _poll_razorpay(ctx.bot, order):
            await query.answer("Payment found ✅")
        else:
            await query.answer("Payment not received yet. It usually takes a few seconds. "
                               "This message updates by itself once it arrives.", show_alert=True)
        return

    credit = await db.find_unclaimed_credit_for_order(order)
    if credit and await db.claim_credit(credit["_id"], order["order_id"]):
        claimed = await db.claim_order_for_late_payment(order["order_id"])
        if claimed:
            await query.answer("Payment found ✅")
            await complete_order(ctx.bot, claimed, credit_id=credit["_id"], utr=credit.get("utr"))
            return
    await query.answer(
        "Payment not detected yet. Bank alerts can take a minute. If you already paid, "
        "send your 12-digit UTR number here as a message.", show_alert=True)


async def on_utr(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """(upi_sms mode) user sends the 12-digit UTR for a late or unmatched payment."""
    utr = UTR_RE.match(update.message.text).group(1)
    order = await db.latest_unpaid_order(update.effective_user.id)
    if not order:
        await update.message.reply_text("No open order. Use /start to choose a plan.")
        return

    credit = await db.find_credit_by_utr(utr)
    if not credit:
        await update.message.reply_text("⏳ Your bank alert has not arrived yet. Wait a minute and send the UTR again.")
        return
    if credit.get("claimed_order") or credit["amount_paise"] != order["amount_paise"]:
        await update.message.reply_text(
            f"⚠️ This UTR is already used or its amount doesn't match your order (₹{fmt_amount(order['amount_paise'])}).")
        return

    if not await db.claim_credit(credit["_id"], order["order_id"]):
        return
    claimed = await db.claim_order_for_late_payment(order["order_id"])
    if claimed:
        await complete_order(ctx.bot, claimed, credit_id=credit["_id"], utr=utr)


async def cmd_grant(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """Admin: /grant <telegram_id> <plan_key>  (manual activation, e.g. after a manual payment)"""
    if len(ctx.args) != 2 or not ctx.args[0].isdigit() or ctx.args[1] not in PLANS:
        await update.message.reply_text(f"Usage: /grant <telegram_id> <{'|'.join(PLANS)}>")
        return
    plan = PLANS[ctx.args[1]]
    expires = await db.activate(f"grant-{secrets.token_hex(4)}", None, int(ctx.args[0]), plan, 0)
    await update.message.reply_text(f"✅ {plan.name} until {expires.astimezone(IST):%d %b %Y} IST")


# ====================== background tick: countdown + polling + expiry ======================
async def poll_orders(ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """Every few seconds: ask Razorpay about each open QR. Works without any webhook."""
    if _poll_lock.locked():
        return
    async with _poll_lock:
        orders = [o for o in await db.list_pending_orders() if o["mode"] == "razorpay"]
        for order in orders:
            try:
                await _poll_razorpay(ctx.bot, order)
            except Exception:   # one bad order must never stop the others
                log.exception("poll_orders: failed for order %s", order.get("order_id"))


async def _tick_one(bot, order: dict, now: datetime) -> None:
    plan = PLANS.get(order["plan"])
    if plan is None:
        return
    remaining = (order["expires_at"] - now).total_seconds()

    if remaining <= 0:
        if order["mode"] == "razorpay" and await _poll_razorpay(bot, order):
            return  # paid at the last second
        if await db.expire_order(order["order_id"]):
            if order.get("rzp_qr_id"):
                await rzp.close_qr(order["rzp_qr_id"])
            hint = ("Use /start to try again." if order["mode"] == "razorpay"
                    else "Already paid? Send your 12-digit UTR number here.")
            await remove_qr_message(bot, order)   # expired QR disappears
            await bot.send_message(chat_id=order["telegram_id"], parse_mode="HTML",
                                   text=f"⌛ <b>Your QR expired.</b>\n{hint}")
        return

    last = order.get("last_edit_at") or order["created_at"]
    if order.get("message_id") and (now - last).total_seconds() >= EDIT_EVERY_SECONDS - 1:
        await _edit_caption(bot, order, order_caption(order, plan, remaining), order_keyboard(order))
        await db.update_order(order["order_id"], {"last_edit_at": now})
        await asyncio.sleep(0.05)


async def tick_orders(ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """Every 30s: refresh the countdown and expire overdue orders."""
    if _tick_lock.locked():
        return
    async with _tick_lock:
        now = datetime.now(timezone.utc)
        for order in await db.list_pending_orders():
            try:
                await _tick_one(ctx.bot, order, now)
            except Exception:   # one bad order must never stop the others
                log.exception("tick_orders: failed for order %s", order.get("order_id"))


def build_application() -> Application:
    app = (Application.builder().token(BOT_TOKEN)
           .read_timeout(30).write_timeout(30).connect_timeout(15).pool_timeout(15)   # default 5s is too short for photo uploads
           .build())
    if app.job_queue is None:
        raise RuntimeError('Install with: pip install "python-telegram-bot[job-queue]"')
    app.job_queue.run_repeating(tick_orders, interval=EDIT_EVERY_SECONDS, first=10)
    if PAYMENT_MODE == "razorpay" and POLL_QR:
        app.job_queue.run_repeating(poll_orders, interval=POLL_INTERVAL_SECONDS, first=5)
        log.info("Payment polling ON: asking Razorpay every %ss (no webhook needed)", POLL_INTERVAL_SECONDS)
    elif PAYMENT_MODE == "razorpay":
        log.warning("Payment polling is OFF (POLL_QR=false): payments are only detected via the webhook!")

    admin = filters.User(user_id=ADMIN_IDS) & filters.ChatType.PRIVATE
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("status", status))
    app.add_handler(CommandHandler("paysupport", cmd_paysupport))
    app.add_handler(CommandHandler("grant", cmd_grant, filters=admin))
    app.add_handler(CallbackQueryHandler(on_buy, pattern=r"^buy:"))
    app.add_handler(CallbackQueryHandler(on_paid, pattern=r"^paid:"))
    app.add_handler(CallbackQueryHandler(on_manual, pattern=r"^manual:"))
    app.add_handler(CallbackQueryHandler(on_cancel, pattern=r"^cancel:"))
    if PAYMENT_MODE == "upi_sms":
        app.add_handler(MessageHandler(filters.ChatType.PRIVATE & filters.Regex(UTR_RE), on_utr))
    return app
