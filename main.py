"""FastAPI app: receives payment notifications AND runs the Telegram bot (polling) in one process.
Run with a single worker:
    uvicorn main:app --host 0.0.0.0 --port 8000
"""
import hmac
import json
import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI, Header, HTTPException, Request

import db
from bot import build_application
from config import PAYMENT_MODE, SMS_WEBHOOK_SECRET
from service import handle_razorpay_credit, handle_sms

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
# Quiet the libraries: httpx prints EVERY request (and your bot token inside the URL!), apscheduler every job run.
# Our own lines (payments, errors) stay visible. Set LOG_LEVEL=DEBUG in .env if you ever need everything.
for _noisy in ("httpx", "httpcore", "hpack"):
    logging.getLogger(_noisy).setLevel(logging.WARNING)
logging.getLogger("apscheduler").setLevel(logging.ERROR)
log = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    await db.init_indexes()
    tg = build_application()
    await tg.initialize()
    if tg.post_init is not None:
        await tg.post_init(tg)
    await tg.start()
    await tg.updater.start_polling()
    app.state.bot = tg.bot
    log.info("Telegram bot started (mode: %s)", PAYMENT_MODE)
    yield
    await tg.updater.stop()
    await tg.stop()
    await tg.shutdown()


app = FastAPI(lifespan=lifespan)


@app.get("/health")
async def health():
    return {"ok": True, "mode": PAYMENT_MODE}


if PAYMENT_MODE == "razorpay":
    from razorpay_client import verify_webhook_signature

    @app.post("/razorpay/webhook")
    async def razorpay_webhook(request: Request,
                               x_razorpay_signature: str | None = Header(default=None)):
        raw = await request.body()  # verify against the RAW body, not re-serialised JSON
        if not verify_webhook_signature(raw, x_razorpay_signature):
            log.warning("Rejected webhook: bad signature")
            raise HTTPException(status_code=400, detail="invalid signature")
        try:
            event = json.loads(raw)
        except ValueError:
            raise HTTPException(status_code=400, detail="invalid json")

        if event.get("event") == "qr_code.credited":
            payload = event["payload"]
            payment = payload["payment"]["entity"]
            qr = payload["qr_code"]["entity"]
            result = await handle_razorpay_credit(app.state.bot, qr_id=qr["id"],
                                                  payment_id=payment["id"], amount_paise=payment["amount"])
            log.info("QR %s payment %s -> %s", qr["id"], payment["id"], result)
        return {"status": "ok"}  # 200 for verified events so Razorpay doesn't retry

else:
    from upi import text_from_body

    @app.post("/sms/notify")
    async def sms_notify(request: Request, secret: str | None = None,
                         x_webhook_secret: str | None = Header(default=None)):
        """Point your SMS-forwarder app here. Secret via header X-Webhook-Secret or ?secret=..."""
        given = (x_webhook_secret or secret or "").encode()
        if not hmac.compare_digest(given, SMS_WEBHOOK_SECRET.encode()):
            raise HTTPException(status_code=403, detail="forbidden")
        text = text_from_body(await request.body(), request.headers.get("content-type", ""))
        result = await handle_sms(app.state.bot, text)  # exceptions -> 500 -> forwarder retries
        log.info("SMS -> %s", result)
        return {"status": result}
