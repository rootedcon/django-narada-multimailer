"""Provider that sends through any Django email backend, anymail ones included."""

import json
import smtplib
import socket
from email import encoders
from email.mime.base import MIMEBase

import django
from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.core.mail import EmailMultiAlternatives, get_connection

from .base import (
    ACCEPTED,
    ACCOUNT_ERROR,
    DOUBTFUL,
    MESSAGE_ERROR,
    PROVIDER_ERROR,
    RECIPIENT_REJECTED,
    UNSUPPORTED,
    AttemptResult,
    Provider,
)

SHORT_NAMES = {
    "postmark": "anymail.backends.postmark.EmailBackend",
    "resend": "narada.backends.resend.EmailBackend",
    "sendgrid": "anymail.backends.sendgrid.EmailBackend",
    "smtp": "django.core.mail.backends.smtp.EmailBackend",
    "console": "django.core.mail.backends.console.EmailBackend",
    "locmem": "django.core.mail.backends.locmem.EmailBackend",
}

# Documented size limits, see docs/provider-capabilities.md.
MAX_SIZES = {
    "postmark": 10 * 1024 * 1024,
    "resend": 40 * 1024 * 1024,
    "sendgrid": 30 * 1024 * 1024,
}

# Messages per native batch request, see docs/provider-capabilities.md.
BATCH_LIMITS = {"postmark": 500, "resend": 100}
BATCH_MAX_BYTES = {"postmark": 50 * 1024 * 1024}
# Resend publishes 10 requests per second per team.
BATCH_INTERVALS = {"resend": 0.1}

# Postmark ErrorCodes that mean the account, token or stream is at fault.
POSTMARK_ACCOUNT_CODES = {10, 412, 413, 1235, 1236, 1480}

# urllib3 errors raised before the request left: nothing was sent.
_NOT_SENT_NAMES = {
    "NewConnectionError",
    "ConnectTimeoutError",
    "NameResolutionError",
    "SSLError",
    "ProxyError",
}


def _exception_chain(exc):
    """Walk an exception, its causes and the reasons wrapped inside it."""
    seen = set()
    stack = [exc]
    while stack:
        current = stack.pop()
        if current is None or id(current) in seen:
            continue
        seen.add(id(current))
        yield current
        stack.append(getattr(current, "__cause__", None))
        stack.append(getattr(current, "__context__", None))
        stack.append(getattr(current, "reason", None))
        stack.extend(a for a in getattr(current, "args", ()) if isinstance(a, BaseException))


def _never_left(exc):
    """True when a network error happened before the request was sent."""
    try:
        import requests
    except ImportError:  # pragma: no cover
        requests = None
    if requests is not None and isinstance(exc, requests.ConnectTimeout):
        return True
    for item in _exception_chain(exc):
        if type(item).__name__ in _NOT_SENT_NAMES:
            return True
        if isinstance(item, (ConnectionRefusedError, socket.gaierror)):
            return True
    return False


def _response_text(exc):
    response = getattr(exc, "response", None)
    if response is None:
        return None
    try:
        return response.text
    except Exception:  # pragma: no cover
        return None


def _postmark_error_code(raw):
    try:
        return json.loads(raw).get("ErrorCode")
    except (TypeError, ValueError, AttributeError):
        return None


class DjangoBackendProvider(Provider):
    """Wraps a Django email backend and classifies what happened."""

    def __init__(self, name, config=None):
        super().__init__(name, config)
        backend = self.config.get("backend", "django")
        if backend == "django":
            backend = settings.EMAIL_BACKEND
        self.backend_path = SHORT_NAMES.get(backend, backend)
        parts = self.backend_path.split(".")
        prefixes = ("anymail.backends.", "narada.backends.")
        self.esp = parts[2] if self.backend_path.startswith(prefixes) else ""
        self.is_anymail = bool(self.esp)
        if "max_size" not in self.config:
            self.max_size = MAX_SIZES.get(self.esp)
        # "batch": False turns the native batch off; "batch_size" lowers it.
        if self.config.get("batch", True):
            limit = BATCH_LIMITS.get(self.esp, 0)
            wanted = self.config.get("batch_size")
            self.batch_limit = min(limit, int(wanted)) if wanted else limit
        self.batch_max_bytes = BATCH_MAX_BYTES.get(self.esp)
        self.batch_replay_safe = self.esp == "resend"
        if "batch_interval" not in self.config:
            self.batch_interval = BATCH_INTERVALS.get(self.esp, 0)

    def connection_kwargs(self, outgoing, timeout):
        from .. import conf

        kwargs = dict(self.config.get("connection") or {})
        credentials = conf.load_callable(conf.get("CREDENTIALS"))
        if credentials is not None:
            kwargs.update(credentials(self.name, self.config) or {})
        kwargs.update(outgoing.options.get("connection") or {})
        if timeout is not None and self.config.get("pass_timeout", True):
            kwargs["timeout"] = timeout
        return kwargs

    def build_message(self, outgoing, connection):
        headers = dict(outgoing.headers)
        headers.setdefault("X-Narada-Id", outgoing.correlation_id)
        message = EmailMultiAlternatives(
            subject=outgoing.subject,
            body=outgoing.text,
            from_email=outgoing.options.get("from_email") or outgoing.sender,
            to=[outgoing.to],
            cc=outgoing.cc,
            bcc=outgoing.bcc,
            reply_to=outgoing.reply_to,
            headers=headers,
            connection=connection,
        )
        if outgoing.html:
            message.attach_alternative(outgoing.html, "text/html")
        for attachment in outgoing.attachments:
            if attachment.content_id:
                message.attach(self._inline_part(attachment))
                if django.VERSION < (6, 0):
                    message.mixed_subtype = "related"
            else:
                message.attach(
                    attachment.filename, attachment.content, attachment.mimetype
                )
        if self.is_anymail:
            # Our id travels as metadata so webhooks and lookups can find it.
            message.metadata = {**outgoing.metadata, "narada_id": outgoing.correlation_id}
            tags = list(outgoing.tags)
            # Postmark accepts a single tag per message.
            message.tags = tags[:1] if self.esp == "postmark" else tags
            esp_extra = outgoing.options.get("esp_extra")
            if esp_extra:
                message.esp_extra = dict(esp_extra)
            if self.esp == "resend" and outgoing.idempotency_key:
                message.narada_idempotency_key = outgoing.idempotency_key
        return message

    @staticmethod
    def _inline_part(attachment):
        maintype, _, subtype = attachment.mimetype.partition("/")
        if django.VERSION >= (6, 0):
            from email.message import MIMEPart

            part = MIMEPart()
            part.set_content(
                attachment.content,
                maintype=maintype,
                subtype=subtype or "octet-stream",
                disposition="inline",
                filename=attachment.filename,
                cid=f"<{attachment.content_id}>",
            )
            return part
        part = MIMEBase(maintype, subtype or "octet-stream")
        part.set_payload(attachment.content)
        encoders.encode_base64(part)
        part.add_header("Content-Disposition", "inline", filename=attachment.filename)
        part.add_header("Content-ID", f"<{attachment.content_id}>")
        return part

    def send(self, outgoing, timeout):
        try:
            connection = get_connection(
                self.backend_path, **self.connection_kwargs(outgoing, timeout)
            )
            message = self.build_message(outgoing, connection)
            sent = message.send()
        except Exception as exc:  # every failure becomes a classified result
            return self.classify_exception(exc)
        return self.classify_success(message, sent)

    def verify(self, delivery, options=None, build_outgoing=None, timeout=None):
        from . import verify

        return verify.run(self, delivery, options or {}, build_outgoing, timeout)

    def batch_supports(self, outgoing):
        if outgoing.cc or outgoing.bcc:
            return "copies are not sent in a batch"
        if self.esp == "resend" and outgoing.attachments:
            return "the Resend batch endpoint takes no attachments"
        return None

    def send_batch(self, outgoings, key, timeout):
        from . import batch_api

        return batch_api.run(self, outgoings, key, timeout)

    def classify_status(self, status, raw):
        """Result for an HTTP error status, the same way for one message or a batch."""
        if status in (408, 429) or status >= 500:
            return PROVIDER_ERROR
        if status in (401, 403):
            return ACCOUNT_ERROR
        if status == 409 and self.esp == "resend":
            # A request with this idempotency key exists or is still running.
            return DOUBTFUL
        if self.esp == "postmark" and _postmark_error_code(raw) in POSTMARK_ACCOUNT_CODES:
            return ACCOUNT_ERROR
        return MESSAGE_ERROR

    def classify_success(self, message, sent):
        status = getattr(message, "anymail_status", None)
        message_id = ""
        if status is not None:
            raw_id = getattr(status, "message_id", None)
            if isinstance(raw_id, (set, frozenset)):
                raw_id = sorted(raw_id)[0] if raw_id else None
            message_id = str(raw_id or "")
            states = getattr(status, "status", None) or set()
            if states and states <= {"rejected", "invalid"}:
                return AttemptResult(
                    RECIPIENT_REJECTED,
                    error_type="recipient_status",
                    error_detail=",".join(sorted(states)),
                    raw=_response_text(status) or self._status_text(status),
                )
        if not sent:
            return AttemptResult(
                PROVIDER_ERROR,
                error_type="not_sent",
                error_detail="backend reported zero messages sent",
            )
        return AttemptResult(ACCEPTED, message_id=message_id)

    @staticmethod
    def _status_text(status):
        response = getattr(status, "esp_response", None)
        try:
            return response.text
        except Exception:
            return None

    def classify_exception(self, exc):
        info = dict(
            error_type=type(exc).__name__,
            error_detail=str(exc),
            raw=_response_text(exc),
            status_code=getattr(exc, "status_code", None),
        )
        try:
            from anymail import exceptions as anymail_exc
        except ImportError:  # pragma: no cover
            anymail_exc = None

        if isinstance(exc, ImproperlyConfigured):
            return AttemptResult(ACCOUNT_ERROR, **info)
        if anymail_exc is not None:
            if isinstance(exc, anymail_exc.AnymailRecipientsRefused):
                return AttemptResult(RECIPIENT_REJECTED, **info)
            if isinstance(exc, anymail_exc.AnymailUnsupportedFeature):
                return AttemptResult(UNSUPPORTED, **info)
            if isinstance(
                exc,
                (anymail_exc.AnymailInvalidAddress, anymail_exc.AnymailSerializationError),
            ):
                return AttemptResult(MESSAGE_ERROR, **info)
            if isinstance(exc, anymail_exc.AnymailAPIError):
                return self._classify_api_error(exc, info)
        return self._classify_generic(exc, info)

    def _classify_api_error(self, exc, info):
        status = info["status_code"]
        if status is None:
            # Network error: either it never left, or we cannot know.
            result = PROVIDER_ERROR if _never_left(exc) else DOUBTFUL
            return AttemptResult(result, **info)
        return AttemptResult(self.classify_status(status, info["raw"]), **info)

    def _classify_generic(self, exc, info):
        if isinstance(exc, smtplib.SMTPRecipientsRefused):
            return AttemptResult(RECIPIENT_REJECTED, **info)
        if isinstance(exc, smtplib.SMTPAuthenticationError):
            return AttemptResult(ACCOUNT_ERROR, **info)
        if isinstance(exc, smtplib.SMTPResponseException):
            info["status_code"] = exc.smtp_code
            # SMTP 4xx is temporary; 5xx is a permanent refusal of the message.
            result = PROVIDER_ERROR if exc.smtp_code < 500 else MESSAGE_ERROR
            return AttemptResult(result, **info)
        if isinstance(exc, smtplib.SMTPConnectError) or _never_left(exc):
            return AttemptResult(PROVIDER_ERROR, **info)
        if isinstance(exc, (TimeoutError, smtplib.SMTPServerDisconnected, ConnectionError)):
            return AttemptResult(DOUBTFUL, **info)
        if isinstance(exc, (ValueError, TypeError)):
            return AttemptResult(MESSAGE_ERROR, **info)
        return AttemptResult(PROVIDER_ERROR, **info)
