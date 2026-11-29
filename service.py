"""Business logic: match bank credits to orders, activate plans, notify users."""
import hashlib
import logging
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from telegram import Bot, InlineKeyboardMarkup
from telegram.error import BadRequest, TelegramError

import db
from config import ADMIN_IDS, CONFETTI_EFFECT_ID, LINK_BOT_USERNAME, NOTIFY_UNMATCHED, PLANS
from style import button, esc, panel, sc
from upi import fmt_amount, parse_credit_sms

log = logging.getLogger(__name__)
IST = ZoneInfo("Asia/Kolkata")


async def remove_qr_message(bot: Bot, order: dict) -> None:
    """Make the QR disappear from the chat (cancel / paid / expired / replaced)."""
    if not order.get("message_id"):
        return
    try:
        await bot.delete_message(chat_id=order["chat_id"], message_id=order["message_id"])
    except TelegramError:
        # couldn't delete it: at least neutralise it so nobody scans a dead QR
        try:
            await bot.edit_message_caption(chat_id=order["chat_id"], message_id=order["message_id"],
                                           caption=panel("qr closed", f"<i>{sc('this qr is no longer valid')}</i>"),
                                           parse_mode="HTML")
        except TelegramError:
            pass


async def complete_order(bot: Bot, order: dict, *, credit_id=None, utr: str | None = None) -> str:
    """Order is already marked paid. Activates the plan and tells the user.
    Returns 'activated', 'duplicate' or 'ignored'."""
    plan = PLANS.get(order["plan"])
    if plan is None:
        log.error("Order %s has unknown plan %s", order["order_id"], order["plan"])
        return "ignored"

    try:
        expires_at = await db.activate(order["order_id"], utr, order["telegram_id"],
                                       plan, order["amount_paise"])
    except Exception:
        await db.revert_order(order["order_id"], credit_id)
        raise
    if expires_at is None:
        return "duplicate"

    chat_id = order["telegram_id"]

    await remove_qr_message(bot, order)   # paid: the QR disappears

    markup = None
    if LINK_BOT_USERNAME:
        markup = InlineKeyboardMarkup(
            [[button("🔗 Open link bot", style="success", url=f"https://t.me/{LINK_BOT_USERNAME}")]])
    text = (
        "<u><b>Plan Update</b></u>\n\n"
        "Your account has been <b>Verified</b> in the following plan:\n"
        f"<blockquote>{esc(plan.name)} - {plan.days}d</blockquote>\n"
        f"<b>Paid:</b> ₹{fmt_amount(order['amount_paise'])}\n"
        f"<b>Active until:</b> {expires_at.astimezone(IST):%d %b %Y, %I:%M %p} IST\n\n"
        "<i>Go back to the link bot and send your link again.</i>"
    )
    try:
        # 🎉 confetti effect (private chats). If Telegram rejects the effect id, send normally.
        extra = {"message_effect_id": CONFETTI_EFFECT_ID} if CONFETTI_EFFECT_ID else {}
        msg = await bot.send_message(chat_id=chat_id, text=text, parse_mode="HTML",
                                     reply_markup=markup, **extra)
    except BadRequest:
        log.warning("confetti effect rejected, sending without it")
        msg = await bot.send_message(chat_id=chat_id, text=text, parse_mode="HTML", reply_markup=markup)
    try:  # keep the latest plan message pinned at the top of the chat
        await bot.unpin_all_chat_messages(chat_id=chat_id)
        await bot.pin_chat_message(chat_id=chat_id, message_id=msg.message_id, disable_notification=True)
    except TelegramError:
        pass
    return "activated"


async def handle_sms(bot: Bot, text: str) -> str:
    """Called by the webhook for every forwarded bank SMS / UPI notification.
    Returns 'ignored' | 'duplicate' | 'matched' | 'unmatched'."""
    credit = parse_credit_sms(text)
    if credit is None:
        return "ignored"

    # Same text within the same minute = forwarder retry. (Unique amounts make a repeat harmless anyway.)
    minute = datetime.now(timezone.utc).strftime("%Y%m%d%H%M")
    sms_hash = hashlib.sha256(f"{minute}|{text.strip()}".encode()).hexdigest()
    doc = await db.save_credit(sms_hash, credit.utr, credit.amount_paise, text)
    if doc is None:
        return "duplicate"

    now = datetime.now(timezone.utc)
    order = await db.claim_pending_order_by_amount(credit.amount_paise, now)
    if order is None:
        log.info("Unmatched credit of ₹%s (utr=%s)", fmt_amount(credit.amount_paise), credit.utr)
        if NOTIFY_UNMATCHED:
            for admin_id in ADMIN_IDS:
                try:
                    await bot.send_message(admin_id, f"💸 Unmatched credit ₹{fmt_amount(credit.amount_paise)}"
                                                     f" · UTR {credit.utr or '—'}")
                except TelegramError:
                    pass
        return "unmatched"

    await db.claim_credit(doc["_id"], order["order_id"])
    await complete_order(bot, order, credit_id=doc["_id"], utr=credit.utr)
    return "matched"


async def handle_razorpay_credit(bot: Bot, *, qr_id: str, payment_id: str, amount_paise: int) -> str:
    """Money arrived on a Razorpay QR (from the webhook OR the polling job).
    Returns 'ignored' | 'duplicate' | 'activated'. Safe to call many times for the same payment."""
    order = await db.get_order_by_qr(qr_id)
    if order is None:
        log.warning("Payment %s for unknown QR %s", payment_id, qr_id)
        return "ignored"
    plan = PLANS.get(order["plan"])
    if plan is None or amount_paise != plan.price_inr * 100:
        # never activate if the amount doesn't match the plan price
        log.error("Amount mismatch for QR %s (got %s)", qr_id, amount_paise)
        return "ignored"
    claimed = await db.claim_order_by_qr(qr_id)   # atomic: webhook and poller can't both win
    if claimed is None:
        return "duplicate"
    # `utr` field stores Razorpay's payment id in this mode
    return await complete_order(bot, claimed, utr=payment_id)
