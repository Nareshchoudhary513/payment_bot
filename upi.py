"""UPI QR generation + bank-SMS parsing (pure helpers, easy to test)."""
import io
import json
import re
from dataclasses import dataclass
from decimal import Decimal
from urllib.parse import parse_qs, quote


# ---------------- QR ----------------
def fmt_amount(amount_paise: int) -> str:
    return f"{amount_paise // 100}.{amount_paise % 100:02d}"


def build_upi_url(vpa: str, name: str, amount_paise: int, note: str) -> str:
    """Standard UPI deep link; every UPI app understands it when scanned as a QR."""
    return (f"upi://pay?pa={quote(vpa, safe='@')}&pn={quote(name)}"
            f"&am={fmt_amount(amount_paise)}&cu=INR&tn={quote(note)}")


def make_qr_png(data: str) -> io.BytesIO:
    import qrcode  # pip install "qrcode[pil]"
    qr = qrcode.QRCode(error_correction=qrcode.constants.ERROR_CORRECT_M, box_size=10, border=4)
    qr.add_data(data)
    qr.make(fit=True)
    buf = io.BytesIO()
    qr.make_image(fill_color="black", back_color="white").save(buf, format="PNG")
    buf.name = "upi_qr.png"
    buf.seek(0)
    return buf


# ---------------- SMS parsing ----------------
@dataclass
class Credit:
    amount_paise: int
    utr: str | None


_DEBIT = re.compile(r"\b(debited|debit|sent to|paid to|withdrawn|spent|purchase|transferred to)\b", re.I)
_CREDIT = re.compile(r"\b(credited|received|deposited|credit)\b", re.I)
_AMOUNT = re.compile(r"(?:rs\.?|inr|₹)\s*([0-9][0-9,]*(?:\.[0-9]{1,2})?)", re.I)
_UTR_LABELLED = re.compile(
    r"(?:utr|rrn|ref(?:erence)?(?:\s*(?:no|number|id))?\.?|txn\s*id|upi\s*ref(?:\s*no)?\.?)\D{0,6}(\d{12})", re.I)
_UTR_ANY = re.compile(r"(?<!\d)(\d{12})(?!\d)")


def parse_credit_sms(text: str) -> Credit | None:
    """Return the credited amount (and UTR if present), or None if this isn't a credit message."""
    credit = _CREDIT.search(text)
    if not credit:
        return None
    debit = _DEBIT.search(text)
    if debit and debit.start() < credit.start():   # "debited from ... credited to ..." = outgoing transfer
        return None
    amt = _AMOUNT.search(text)
    if not amt:
        return None
    amount_paise = int((Decimal(amt.group(1).replace(",", "")) * 100).to_integral_value())
    utr_m = _UTR_LABELLED.search(text) or _UTR_ANY.search(text)
    return Credit(amount_paise=amount_paise, utr=utr_m.group(1) if utr_m else None)


_TEXT_KEYS = ("text", "message", "msg", "content", "body", "sms", "notification", "title")


def text_from_body(raw: bytes, content_type: str = "") -> str:
    """SMS-forwarder apps differ: JSON, form-encoded or plain text. Accept all three."""
    s = raw.decode("utf-8", errors="ignore").strip()
    if "x-www-form-urlencoded" in content_type:
        q = parse_qs(s)
        parts = [q[k][0] for k in _TEXT_KEYS if q.get(k)]
        return " ".join(parts) if parts else s
    try:
        data = json.loads(s)
    except ValueError:
        return s
    if isinstance(data, dict):
        parts = [str(data[k]) for k in _TEXT_KEYS if data.get(k)]
        return " ".join(parts) if parts else json.dumps(data, ensure_ascii=False)
    return str(data)
