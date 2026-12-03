"""Resend backend that sends Narada's idempotency key with each request."""

from anymail.backends.resend import EmailBackend as AnymailResendBackend


class EmailBackend(AnymailResendBackend):
    """Anymail's Resend backend plus the Idempotency-Key request header."""

    def build_message_payload(self, message, defaults):
        payload = super().build_message_payload(message, defaults)
        key = getattr(message, "narada_idempotency_key", None)
        if key:
            payload.headers["Idempotency-Key"] = key
        return payload
