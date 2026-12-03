"""Verification of doubtful sends: each provider has its own way to answer.

Postmark: outbound message search by our metadata field.
Resend: no search exists; the same request is replayed with its idempotency key.
SendGrid: Email Logs search by recipient and time, then custom_args per message.
See docs/provider-capabilities.md for the sources.
"""

import logging
from datetime import timedelta
from datetime import timezone as dt_timezone

import requests
from django.core.exceptions import ImproperlyConfigured

from .base import (
    ACCEPTED,
    ACCOUNT_ERROR,
    MESSAGE_ERROR,
    RECIPIENT_REJECTED,
    UNSUPPORTED,
    VerifyResult,
)

logger = logging.getLogger("narada")

USER_AGENT = "django-narada-multimailer"
# Most SendGrid log entries inspected for one doubtful send.
SENDGRID_MAX_CANDIDATES = 20
# Search this long before the delivery was created, to absorb clock differences.
SENDGRID_WINDOW_MARGIN = timedelta(minutes=5)

# A replay answered with one of these was not accepted the first time either.
_REPLAY_NOT_ACCEPTED = {MESSAGE_ERROR, ACCOUNT_ERROR, RECIPIENT_REJECTED, UNSUPPORTED}


def http(method, url, **kwargs):
    """Single place where verification talks to a provider API."""
    return requests.request(method, url, **kwargs)


def _setting(provider, name, esp_name, options, default=None):
    """Read a backend option the same way the anymail backend would."""
    from anymail.utils import get_anymail_setting

    class _Blank:
        to = ""
        options = {}

    blank = _Blank()
    blank.options = options
    kwargs = provider.connection_kwargs(blank, None)
    if default is None:
        return get_anymail_setting(name, esp_name=esp_name, kwargs=kwargs, allow_bare=True)
    return get_anymail_setting(name, esp_name=esp_name, kwargs=kwargs, default=default)


def _base_url(provider, esp_name, options, default):
    url = _setting(provider, "api_url", esp_name, options, default=default)
    return url if url.endswith("/") else url + "/"


def run(provider, delivery, options, build_outgoing, timeout):
    """Dispatch to the verifier of this provider's ESP; unknown ESPs cannot verify."""
    verifier = {"postmark": postmark, "resend": resend, "sendgrid": sendgrid}.get(
        provider.esp
    )
    if verifier is None:
        return VerifyResult(None, detail="this provider has no verification")
    try:
        return verifier(provider, delivery, options, build_outgoing, timeout)
    except (requests.RequestException, ImproperlyConfigured, ValueError) as exc:
        # Network trouble, missing credentials or an unreadable answer: unknown.
        return VerifyResult(None, detail=f"{type(exc).__name__}: {exc}")


def postmark(provider, delivery, options, build_outgoing, timeout):
    """Search outbound messages by the metadata field that carries our id."""
    esp_extra = options.get("esp_extra") or {}
    token = esp_extra.get("server_token") or _setting(
        provider, "server_token", "Postmark", options
    )
    # The search only looks at one stream and defaults to "outbound".
    stream = esp_extra.get("MessageStream") or _setting(
        provider, "message_stream", "Postmark", options, default="outbound"
    )
    base = _base_url(provider, "Postmark", options, "https://api.postmarkapp.com/")
    response = http(
        "GET",
        base + "messages/outbound",
        params={
            "count": 1,
            "offset": 0,
            "metadata_narada_id": str(delivery.correlation_id),
            "messagestream": stream,
        },
        headers={
            "Accept": "application/json",
            "X-Postmark-Server-Token": token,
            "User-Agent": USER_AGENT,
        },
        timeout=timeout,
    )
    if response.status_code != 200:
        return VerifyResult(None, detail=f"HTTP {response.status_code}")
    messages = response.json().get("Messages") or []
    if not messages:
        return VerifyResult(False, detail="not found in outbound search")
    return VerifyResult(True, message_id=str(messages[0].get("MessageID", "")))


def resend(provider, delivery, options, build_outgoing, timeout):
    """Replay the identical request: the idempotency key makes it safe."""
    if build_outgoing is None:
        return VerifyResult(None, detail="the message is needed to replay it")
    attempt = provider.send(build_outgoing(), timeout)
    if attempt.result == ACCEPTED:
        return VerifyResult(True, message_id=attempt.message_id, attempt=attempt)
    if attempt.result in _REPLAY_NOT_ACCEPTED:
        return VerifyResult(False, detail=attempt.error_detail, attempt=attempt)
    return VerifyResult(None, detail=attempt.error_detail, attempt=attempt)


def sendgrid(provider, delivery, options, build_outgoing, timeout):
    """Find recent messages to the recipient and read their custom_args."""
    recipient = delivery.recipient
    if "'" in recipient or "\\" in recipient:
        return VerifyResult(None, detail="recipient cannot be used in a log query")
    key = _setting(provider, "api_key", "SendGrid", options)
    base = _base_url(provider, "SendGrid", options, "https://api.sendgrid.com/v3/")
    headers = {
        "Authorization": f"Bearer {key}",
        "Accept": "application/json",
        "User-Agent": USER_AGENT,
    }
    since = (delivery.created_at - SENDGRID_WINDOW_MARGIN).astimezone(dt_timezone.utc)
    query = (
        f"to_email = '{recipient}' AND "
        f'sg_message_id_created_at >= TIMESTAMP "{since:%Y-%m-%dT%H:%M:%SZ}"'
    )
    response = http(
        "POST",
        base + "logs",
        json={"query": query, "limit": SENDGRID_MAX_CANDIDATES + 1},
        headers=headers,
        timeout=timeout,
    )
    if response.status_code != 200:
        return VerifyResult(None, detail=f"HTTP {response.status_code}")
    candidates = response.json().get("messages") or []
    if len(candidates) > SENDGRID_MAX_CANDIDATES:
        return VerifyResult(None, detail="too many recent messages to tell apart")
    wanted = str(delivery.correlation_id)
    unknown = False
    for candidate in candidates:
        message_id = candidate.get("sg_message_id")
        if not message_id:
            continue
        detail = http("GET", f"{base}logs/{message_id}", headers=headers, timeout=timeout)
        if detail.status_code != 200:
            unknown = True
            continue
        custom_args = detail.json().get("custom_args") or {}
        if custom_args.get("narada_id") == wanted:
            return VerifyResult(True, message_id=str(message_id))
    if unknown:
        return VerifyResult(None, detail="some log entries could not be read")
    return VerifyResult(False, detail="not found in the email logs")
