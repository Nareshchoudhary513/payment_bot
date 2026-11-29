"""Custom exception hierarchy so callers can handle failures precisely."""


class BotError(Exception):
    """Base class for all application errors."""


class RazorpayError(BotError):
    """Razorpay API returned an error or was unreachable."""


class WebhookVerificationError(BotError):
    """Webhook signature missing or invalid."""
