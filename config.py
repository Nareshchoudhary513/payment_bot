"""Payment bot configuration. All secrets come from environment variables."""
import os
from dataclasses import dataclass

from dotenv import load_dotenv

load_dotenv()


def _require(name: str) -> str:
    value = os.getenv(name)
    if not value:
        raise RuntimeError(f"Missing required environment variable: {name}")
    return value


BOT_TOKEN = _require("PAYMENT_BOT_TOKEN")

# "razorpay" = Razorpay UPI QR (needs LIVE keys)   |   "upi_sms" = your own UPI ID + bank-SMS verification
PAYMENT_MODE = os.getenv("PAYMENT_MODE", "razorpay").lower()
if PAYMENT_MODE not in ("razorpay", "upi_sms"):
    raise RuntimeError("PAYMENT_MODE must be 'razorpay' or 'upi_sms'")

# How long a QR stays payable. Shown to the user as a live countdown.
ORDER_VALIDITY_MINUTES = int(os.getenv("ORDER_VALIDITY_MINUTES", "15"))

if PAYMENT_MODE == "razorpay":
    RZP_KEY_ID = _require("RAZORPAY_KEY_ID")
    RZP_KEY_SECRET = _require("RAZORPAY_KEY_SECRET")
    RZP_WEBHOOK_SECRET = _require("RAZORPAY_WEBHOOK_SECRET")
    # Also ask Razorpay every 30s about open QRs, so payments are detected even if the webhook is down
    POLL_QR = os.getenv("POLL_QR", "true").strip().lower() in ("true", "1", "yes")
    POLL_INTERVAL_SECONDS = int(os.getenv("POLL_INTERVAL_SECONDS", "10"))
    UPI_ID = PAYEE_NAME = SMS_WEBHOOK_SECRET = ""
else:
    UPI_ID = _require("UPI_ID")
    PAYEE_NAME = os.getenv("PAYEE_NAME", "Lucifer Premium")
    SMS_WEBHOOK_SECRET = _require("SMS_WEBHOOK_SECRET")
    RZP_KEY_ID = RZP_KEY_SECRET = RZP_WEBHOOK_SECRET = ""
    POLL_QR = False
    POLL_INTERVAL_SECONDS = 10

# Telegram user IDs allowed to use /grant (comma separated)
ADMIN_IDS = [int(x) for x in os.getenv("ADMIN_IDS", "").split(",") if x.strip()]
# (upi_sms mode) ping admins when a bank credit matches no order
NOTIFY_UNMATCHED = os.getenv("NOTIFY_UNMATCHED", "false").lower() == "true"

# MUST be the same database the link bot uses (that's how they share subscriptions)
MONGO_URI = os.getenv("MONGO_URI", "mongodb://localhost:27017")
MONGO_DB = os.getenv("MONGO_DB", "subbot")

# Shown by /paysupport and the "Pay Manually (If Failed)" button, e.g. SUPPORT_USERNAME=YourSupportUsername
SUPPORT_USERNAME = os.getenv("SUPPORT_USERNAME", "").lstrip("@")

# Optional: after payment, show a button that opens the link bot
LINK_BOT_USERNAME = os.getenv("LINK_BOT_USERNAME", "").lstrip("@")

# Confetti message effect on the payment-confirmed message (private chats). Empty = off.
CONFETTI_EFFECT_ID = os.getenv("CONFETTI_EFFECT_ID", "5046509860389126442")


@dataclass(frozen=True)
class Plan:
    key: str          # short, stable id used in callback data / DB
    name: str
    price_inr: int    # whole rupees
    days: int
    badge: str = ""   # e.g. "🔥 BEST VALUE" (shown in the plan list, button turns green)


# >>> EDIT YOUR PLANS HERE <<<  (upi_sms mode: keep prices at least ₹1 apart)
PLANS: dict[str, Plan] = {
    p.key: p
    for p in (
        Plan("basic", "Basic", 1, 7),
        Plan("pro", "Pro", 49, 30, "🔥 BEST VALUE"),
        Plan("max", "Max", 99, 90),
    )
}
