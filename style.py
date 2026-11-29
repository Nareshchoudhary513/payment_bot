"""⚡ Neon tech panel style helpers (HTML parse mode). Change the look in ONE place."""
import html
from datetime import datetime

from telegram import InlineKeyboardButton

_SC = str.maketrans({
    "a": "ᴀ", "b": "ʙ", "c": "ᴄ", "d": "ᴅ", "e": "ᴇ", "f": "ꜰ", "g": "ɢ", "h": "ʜ",
    "i": "ɪ", "j": "ᴊ", "k": "ᴋ", "l": "ʟ", "m": "ᴍ", "n": "ɴ", "o": "ᴏ", "p": "ᴘ",
    "q": "ǫ", "r": "ʀ", "s": "ꜱ", "t": "ᴛ", "u": "ᴜ", "v": "ᴠ", "w": "ᴡ", "y": "ʏ", "z": "ᴢ",
})

DIV = "━━━━━━━━━━━━━━"


def button(text: str, style: str | None = None, **kwargs) -> InlineKeyboardButton:
    """Coloured button: style = 'success' (green) | 'danger' (red) | 'primary' (blue).
    Needs python-telegram-bot >= 22.7; on older versions it silently falls back to a normal button."""
    if style:
        try:
            return InlineKeyboardButton(text, style=style, **kwargs)
        except TypeError:
            pass
    return InlineKeyboardButton(text, **kwargs)


def esc(text) -> str:
    return html.escape(str(text), quote=False)


def sc(text: str) -> str:
    """small-caps look: 'daily limit' -> 'ᴅᴀɪʟʏ ʟɪᴍɪᴛ' (x has no small-cap glyph, stays x)"""
    return text.lower().translate(_SC)


def bar(value: float, total: float, width: int = 10) -> str:
    """▰▰▰▰▰▰▱▱▱▱ progress bar"""
    if total <= 0:
        return "▱" * width
    filled = round(width * max(0.0, min(value, total)) / total)
    if value > 0 and filled == 0:
        filled = 1
    return "▰" * filled + "▱" * (width - filled)


def panel(title: str, *lines: str) -> str:
    return f"⚡ <b>{sc(title)}</b>\n{DIV}\n" + "\n".join(lines)


def row(icon: str, label: str, value) -> str:
    return f"{icon} {sc(label)} ▸ <b>{esc(value)}</b>"


def status_panel(user: dict, now: datetime, tz) -> str:
    """Subscription card. Works for both bots (reads the shared `users` document)."""
    expires = user["expires_at"]
    left = (expires - now).total_seconds()
    start = user.get("period_start") or now
    total = max((expires - start).total_seconds(), left)
    days_left = int(left // 86400)
    hours_left = int(left % 86400 // 3600)
    left_txt = f"{days_left}d {hours_left}h" if days_left < 3 else f"{days_left} days"
    return panel(
        "subscription panel",
        row("👤", "plan", str(user.get("plan", "")).title()),
        row("⏳", "expires", f"{expires.astimezone(tz):%d %b %Y, %I:%M %p} IST"),
        "",
        f"{bar(left, total)} <b>{left_txt}</b> {sc('left')}",
    )
