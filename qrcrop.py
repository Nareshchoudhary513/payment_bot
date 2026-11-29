import io
from PIL import Image, ImageOps


def crop_qr(data):
    """
    Crop Razorpay QR poster to only QR + BHIM/UPI header.
    """

    raw = data.getvalue() if isinstance(data, io.BytesIO) else data

    img = Image.open(io.BytesIO(raw)).convert("RGB")

    w, h = img.size

    left = int(w * 0.20)
    top = int(h * 0.34)
    right = int(w * 0.80)
    bottom = int(h * 0.68)

    qr = img.crop((left, top, right, bottom))

    qr = ImageOps.expand(qr, border=20, fill="white")

    out = io.BytesIO()
    qr.save(out, format="PNG")
    out.name = "qr.png"
    out.seek(0)

    return out