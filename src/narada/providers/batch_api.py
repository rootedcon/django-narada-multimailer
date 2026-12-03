"""Native batch requests: many different messages in one call.

anymail only batches messages that share their content, so these two endpoints
are called directly. Payloads follow what anymail sends for a single message
(metadata, tags, headers), so webhooks are read the same way.
Postmark: POST /email/batch, one result per message.
Resend: POST /emails/batch with an Idempotency-Key, all or nothing.
See docs/provider-capabilities.md for the sources.
"""

import json
from base64 import b64encode

import requests
from django.core.exceptions import ImproperlyConfigured

from .base import (
    ACCEPTED,
    ACCOUNT_ERROR,
    DOUBTFUL,
    MESSAGE_ERROR,
    PROVIDER_ERROR,
    RECIPIENT_REJECTED,
    UNSUPPORTED,
    AttemptResult,
    BatchResult,
)
from .verify import USER_AGENT, _base_url, _setting

# Postmark ErrorCode for a recipient it will not send to (inactive).
POSTMARK_INACTIVE = 406


def http(method, url, **kwargs):
    """Single place where batch sending talks to a provider API."""
    return requests.request(method, url, **kwargs)


def run(provider, outgoings, key, timeout):
    """Dispatch to the batch sender of this provider's ESP."""
    from .django_backend import _never_left

    sender = {"postmark": postmark, "resend": resend}.get(provider.esp)
    if sender is None or not outgoings:
        return BatchResult(UNSUPPORTED, error_detail="this provider has no native batch")
    try:
        return sender(provider, outgoings, key, timeout)
    except ImproperlyConfigured as exc:
        return BatchResult(ACCOUNT_ERROR, error_type=type(exc).__name__, error_detail=str(exc))
    except requests.RequestException as exc:
        # Either the request never left, or we cannot know what happened to it.
        result = PROVIDER_ERROR if _never_left(exc) else DOUBTFUL
        return BatchResult(result, error_type=type(exc).__name__, error_detail=str(exc))
    except (ValueError, KeyError, TypeError) as exc:
        # The provider answered 2xx with something we cannot read.
        return BatchResult(DOUBTFUL, error_type=type(exc).__name__, error_detail=str(exc))


def _retry_after(response):
    try:
        return float(response.headers.get("Retry-After"))
    except (TypeError, ValueError, AttributeError):
        return None


def _http_error(provider, response):
    raw = response.text
    return BatchResult(
        provider.classify_status(response.status_code, raw),
        status_code=response.status_code,
        error_type="HTTPError",
        error_detail=f"HTTP {response.status_code}: {raw[:500]}",
        raw=raw,
        retry_after=_retry_after(response) if response.status_code == 429 else None,
    )


def _b64(content):
    if isinstance(content, str):
        content = content.encode()
    return b64encode(content).decode("ascii")


def _sender(outgoing):
    return outgoing.options.get("from_email") or outgoing.sender


def _headers(outgoing):
    headers = dict(outgoing.headers)
    headers.setdefault("X-Narada-Id", outgoing.correlation_id)
    return {name: str(value) for name, value in headers.items()}


def postmark_message(outgoing, stream):
    esp_extra = dict(outgoing.options.get("esp_extra") or {})
    esp_extra.pop("server_token", None)
    data = {
        "From": _sender(outgoing),
        "To": outgoing.to,
        "Subject": outgoing.subject,
        "Headers": [{"Name": n, "Value": v} for n, v in _headers(outgoing).items()],
        "Metadata": {**outgoing.metadata, "narada_id": outgoing.correlation_id},
        "MessageStream": stream,
    }
    if outgoing.text:
        data["TextBody"] = outgoing.text
    if outgoing.html:
        data["HtmlBody"] = outgoing.html
    if outgoing.reply_to:
        data["ReplyTo"] = ", ".join(outgoing.reply_to)
    if outgoing.tags:
        # Postmark accepts a single tag per message.
        data["Tag"] = outgoing.tags[0]
    if outgoing.attachments:
        data["Attachments"] = [
            {
                "Name": a.filename,
                "Content": _b64(a.content),
                "ContentType": a.mimetype,
                **({"ContentID": f"cid:{a.content_id}"} if a.content_id else {}),
            }
            for a in outgoing.attachments
        ]
    data.update(esp_extra)
    return data


def postmark(provider, outgoings, key, timeout):
    options = outgoings[0].options
    esp_extra = options.get("esp_extra") or {}
    token = esp_extra.get("server_token") or _setting(
        provider, "server_token", "Postmark", options
    )
    stream = esp_extra.get("MessageStream") or _setting(
        provider, "message_stream", "Postmark", options, default="outbound"
    )
    base = _base_url(provider, "Postmark", options, "https://api.postmarkapp.com/")
    response = http(
        "POST",
        base + "email/batch",
        data=json.dumps([postmark_message(o, stream) for o in outgoings]),
        headers={
            "Accept": "application/json",
            "Content-Type": "application/json",
            "X-Postmark-Server-Token": token,
            "User-Agent": USER_AGENT,
        },
        timeout=timeout,
    )
    if response.status_code != 200:
        return _http_error(provider, response)
    answers = response.json()
    if not isinstance(answers, list) or len(answers) != len(outgoings):
        raise ValueError("Postmark answered a different number of results")
    from .django_backend import POSTMARK_ACCOUNT_CODES

    items = []
    for answer in answers:
        code = answer.get("ErrorCode", 0)
        if code == 0:
            items.append(AttemptResult(ACCEPTED, message_id=str(answer.get("MessageID", ""))))
            continue
        if code == POSTMARK_INACTIVE:
            result = RECIPIENT_REJECTED
        elif code in POSTMARK_ACCOUNT_CODES:
            result = ACCOUNT_ERROR
        else:
            result = MESSAGE_ERROR
        items.append(
            AttemptResult(
                result,
                status_code=422,
                error_type=f"PostmarkErrorCode{code}",
                error_detail=str(answer.get("Message", "")),
                raw=json.dumps(answer),
            )
        )
    return BatchResult(ACCEPTED, items=items, status_code=200)


def resend_message(outgoing):
    headers = _headers(outgoing)
    # Same custom headers anymail uses, so its webhook reads them back.
    headers["X-Metadata"] = json.dumps(
        {**outgoing.metadata, "narada_id": outgoing.correlation_id}, sort_keys=True
    )
    if outgoing.tags:
        headers["X-Tags"] = json.dumps(list(outgoing.tags))
    data = {
        "from": _sender(outgoing),
        "to": [outgoing.to],
        "subject": outgoing.subject,
        "headers": headers,
    }
    if outgoing.text:
        data["text"] = outgoing.text
    if outgoing.html:
        data["html"] = outgoing.html
    if outgoing.reply_to:
        data["reply_to"] = list(outgoing.reply_to)
    data.update(outgoing.options.get("esp_extra") or {})
    return data


def resend(provider, outgoings, key, timeout):
    options = outgoings[0].options
    api_key = _setting(provider, "api_key", "Resend", options)
    base = _base_url(provider, "Resend", options, "https://api.resend.com/")
    # Built the same way every time: a replay must be byte for byte identical.
    body = json.dumps([resend_message(o) for o in outgoings], sort_keys=True)
    response = http(
        "POST",
        base + "emails/batch",
        data=body,
        headers={
            "Authorization": f"Bearer {api_key}",
            "Accept": "application/json",
            "Content-Type": "application/json",
            "Idempotency-Key": key,
            "User-Agent": USER_AGENT,
        },
        timeout=timeout,
    )
    if not 200 <= response.status_code < 300:
        return _http_error(provider, response)
    data = response.json()["data"]
    if len(data) != len(outgoings):
        raise ValueError("Resend answered a different number of results")
    items = [AttemptResult(ACCEPTED, message_id=str(item["id"])) for item in data]
    return BatchResult(ACCEPTED, items=items, status_code=response.status_code)
