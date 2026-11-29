"""MongoDB access (Motor). The payment bot WRITES subscriptions here;
the link bot reads the same `users` collection (unchanged)."""
import random
import secrets
from datetime import datetime, timedelta, timezone

from motor.motor_asyncio import AsyncIOMotorClient
from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError

from config import MONGO_DB, MONGO_URI, Plan

_client = AsyncIOMotorClient(MONGO_URI, tz_aware=True)
db = _client[MONGO_DB]


async def init_indexes() -> None:
    await db.users.create_index("telegram_id", unique=True)
    await db.upi_orders.create_index("order_id", unique=True)
    try:  # older version of this index blocked Razorpay orders (they share the plan price)
        await db.upi_orders.drop_index("uniq_pending_amount")
    except Exception:
        pass
    # upi_sms mode: two PENDING orders can never share an amount => a credit maps to exactly one order
    await db.upi_orders.create_index("amount_paise", unique=True, name="uniq_pending_amount_v2",
                                     partialFilterExpression={"status": "pending", "mode": "upi_sms"})
    await db.upi_orders.create_index("rzp_qr_id", unique=True,
                                     partialFilterExpression={"rzp_qr_id": {"$type": "string"}})
    await db.upi_orders.create_index([("telegram_id", 1), ("created_at", -1)])
    await db.upi_credits.create_index("sms_hash", unique=True)
    await db.upi_credits.create_index("utr", unique=True,
                                      partialFilterExpression={"utr": {"$type": "string"}})
    await db.upi_payments.create_index("order_id", unique=True)


# ---------------- orders ----------------
async def supersede_pending(telegram_id: int) -> list[dict]:
    """A user has one live order at a time. Returns the old ones (marked expired)."""
    old = await db.upi_orders.find({"telegram_id": telegram_id, "status": "pending"}).to_list(20)
    if old:
        await db.upi_orders.update_many({"telegram_id": telegram_id, "status": "pending"},
                                        {"$set": {"status": "expired"}})
    return old


async def create_order(telegram_id: int, plan: Plan, validity_min: int, mode: str, *,
                       order_id: str | None = None, rzp_qr_id: str | None = None,
                       user_name: str = "") -> dict | None:
    """razorpay mode: exact plan price, one Razorpay QR per order.
    upi_sms mode: unique amount (price + 1..99 paise) so a bank SMS maps to one order."""
    now = datetime.now(timezone.utc)
    base_doc = {
        "order_id": order_id or secrets.token_hex(4), "telegram_id": telegram_id, "plan": plan.key,
        "mode": mode, "status": "pending", "created_at": now,
        "expires_at": now + timedelta(minutes=validity_min),
        "chat_id": None, "message_id": None, "last_edit_at": now, "user_name": user_name,
    }
    if mode == "razorpay":
        order = {**base_doc, "amount_paise": plan.price_inr * 100, "rzp_qr_id": rzp_qr_id}
        await db.upi_orders.insert_one(order)
        return order

    base = plan.price_inr * 100
    for _ in range(5):  # retry on the rare race with another user picking the same amount
        taken = {d["amount_paise"] async for d in db.upi_orders.find(
            {"status": "pending", "mode": "upi_sms", "amount_paise": {"$gt": base, "$lt": base + 100}},
            {"amount_paise": 1})}
        free = [base + off for off in range(1, 100) if base + off not in taken]
        if not free:
            return None
        order = {**base_doc, "amount_paise": random.choice(free)}
        try:
            await db.upi_orders.insert_one(order)
            return order
        except DuplicateKeyError:
            continue
    return None


async def set_order_message(order_id: str, chat_id: int, message_id: int) -> None:
    await db.upi_orders.update_one({"order_id": order_id},
                                   {"$set": {"chat_id": chat_id, "message_id": message_id}})


async def get_order(order_id: str) -> dict | None:
    return await db.upi_orders.find_one({"order_id": order_id})


async def get_order_by_qr(qr_id: str) -> dict | None:
    return await db.upi_orders.find_one({"rzp_qr_id": qr_id})


async def claim_order_by_qr(qr_id: str) -> dict | None:
    """Atomic: money arrived for this Razorpay QR. Accepts expired/cancelled orders too (payment is real)."""
    return await db.upi_orders.find_one_and_update(
        {"rzp_qr_id": qr_id, "status": {"$in": ["pending", "expired", "cancelled"]}},
        {"$set": {"status": "paid", "paid_at": datetime.now(timezone.utc)}},
        return_document=ReturnDocument.AFTER)


async def list_pending_orders(limit: int = 200) -> list[dict]:
    return await db.upi_orders.find({"status": "pending"}).limit(limit).to_list(limit)


async def update_order(order_id: str, fields: dict) -> None:
    await db.upi_orders.update_one({"order_id": order_id}, {"$set": fields})


async def expire_order(order_id: str) -> bool:
    res = await db.upi_orders.update_one({"order_id": order_id, "status": "pending"},
                                         {"$set": {"status": "expired"}})
    return res.modified_count == 1


async def cancel_order(order_id: str, telegram_id: int) -> dict | None:
    return await db.upi_orders.find_one_and_update(
        {"order_id": order_id, "telegram_id": telegram_id, "status": "pending"},
        {"$set": {"status": "cancelled"}}, return_document=ReturnDocument.BEFORE)


async def claim_pending_order_by_amount(amount_paise: int, now: datetime) -> dict | None:
    """Atomic: an incoming credit takes the live order with exactly that amount."""
    return await db.upi_orders.find_one_and_update(
        {"status": "pending", "amount_paise": amount_paise, "expires_at": {"$gt": now}},
        {"$set": {"status": "paid", "paid_at": now}}, return_document=ReturnDocument.AFTER)


async def claim_order_for_late_payment(order_id: str) -> dict | None:
    """Order may already be 'expired' when the user proves a late payment."""
    return await db.upi_orders.find_one_and_update(
        {"order_id": order_id, "status": {"$in": ["pending", "expired"]}},
        {"$set": {"status": "paid", "paid_at": datetime.now(timezone.utc)}},
        return_document=ReturnDocument.AFTER)


async def revert_order(order_id: str, credit_id=None) -> None:
    """Activation failed: put things back so a retry (or the user's button) can succeed."""
    await db.upi_orders.update_one({"order_id": order_id, "status": "paid"},
                                   {"$set": {"status": "pending"}})
    if credit_id is not None:
        await db.upi_credits.update_one({"_id": credit_id}, {"$set": {"claimed_order": None}})


async def expire_due_orders(now: datetime) -> list[dict]:
    """Flip overdue pending orders to 'expired'; returns them so the QR messages can be updated."""
    docs = await db.upi_orders.find(
        {"status": "pending", "expires_at": {"$lte": now}}).limit(100).to_list(100)
    done = []
    for d in docs:
        res = await db.upi_orders.update_one({"order_id": d["order_id"], "status": "pending"},
                                             {"$set": {"status": "expired"}})
        if res.modified_count:
            done.append(d)
    return done


async def latest_unpaid_order(telegram_id: int, within_hours: int = 24) -> dict | None:
    since = datetime.now(timezone.utc) - timedelta(hours=within_hours)
    return await db.upi_orders.find_one(
        {"telegram_id": telegram_id, "status": {"$in": ["pending", "expired"]},
         "created_at": {"$gte": since}}, sort=[("created_at", -1)])


# ---------------- credits (bank SMS) ----------------
async def save_credit(sms_hash: str, utr: str | None, amount_paise: int, raw: str) -> dict | None:
    doc = {"sms_hash": sms_hash, "utr": utr, "amount_paise": amount_paise,
           "received_at": datetime.now(timezone.utc), "claimed_order": None, "raw": raw[:300]}
    try:
        await db.upi_credits.insert_one(doc)
    except DuplicateKeyError:
        return None
    return doc


async def claim_credit(credit_id, order_id: str) -> bool:
    res = await db.upi_credits.update_one({"_id": credit_id, "claimed_order": None},
                                          {"$set": {"claimed_order": order_id}})
    return res.modified_count == 1


async def find_credit_by_utr(utr: str) -> dict | None:
    return await db.upi_credits.find_one({"utr": utr})


async def find_unclaimed_credit_for_order(order: dict) -> dict | None:
    return await db.upi_credits.find_one({
        "amount_paise": order["amount_paise"], "claimed_order": None,
        "received_at": {"$gte": order["created_at"]}})


# ---------------- subscriptions ----------------
async def get_user(telegram_id: int) -> dict | None:
    return await db.users.find_one({"telegram_id": telegram_id})


async def cancel_subscription(telegram_id: int) -> dict | None:
    """Immediately expire an active subscription; return its previous document."""
    now = datetime.now(timezone.utc)
    return await db.users.find_one_and_update(
        {"telegram_id": telegram_id, "expires_at": {"$gt": now}},
        {"$set": {"expires_at": now, "updated_at": now}},
        return_document=ReturnDocument.BEFORE,
    )


async def activate(order_id: str, utr: str | None, telegram_id: int,
                   plan: Plan, amount_paise: int) -> datetime | None:
    """Record the payment and extend the subscription.
    Returns the new expiry, or None if this order was already processed."""
    now = datetime.now(timezone.utc)
    try:
        await db.upi_payments.insert_one({
            "order_id": order_id, "utr": utr, "telegram_id": telegram_id,
            "plan": plan.key, "amount_paise": amount_paise, "created_at": now,
        })
    except DuplicateKeyError:
        return None

    try:
        user = await get_user(telegram_id)
        still_active = bool(user and user["expires_at"] > now)
        base = user["expires_at"] if still_active else now
        expires_at = base + timedelta(days=plan.days)
        # period_start only feeds the progress bar in /status (kept across early renewals)
        period_start = user.get("period_start", now) if still_active else now
        await db.users.update_one(
            {"telegram_id": telegram_id},
            {"$set": {"plan": plan.key, "expires_at": expires_at,
                      "period_start": period_start, "updated_at": now}},
            upsert=True,
        )
    except Exception:
        # Roll back the idempotency record so a retry can activate properly
        await db.upi_payments.delete_one({"order_id": order_id})
        raise
    return expires_at
