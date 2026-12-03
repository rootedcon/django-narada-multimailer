"""Provider suppression APIs: remove, add and list, one function set per ESP.

Every operation returns (status, detail): "done", "retry" (temporary trouble)
or "failed" (the provider will never do it). See docs/provider-capabilities.md.
"""

from urllib.parse import quote

import requests
from django.core.exceptions import ImproperlyConfigured

from .. import conf
from . import verify
from .verify import USER_AGENT

DONE, RETRY, FAILED = "done", "retry", "failed"
SUPPORTED = ("postmark", "resend", "sendgrid")

# SendGrid lists Narada may clean. Unsubscribes are a preference: never touched.
SENDGRID_REMOVABLE = ("bounces", "blocks", "spam_reports", "invalid_emails")
SENDGRID_IMPORTABLE = {
    "bounces": "bounce",
    "spam_reports": "complaint",
    "invalid_emails": "bounce",
}
POSTMARK_REASONS = {"HardBounce": "bounce", "SpamComplaint": "complaint"}
RESEND_REASONS = {"bounce": "bounce", "complaint": "complaint", "manual": "manual"}


def _temporary(status_code):
    return status_code in (408, 429) or status_code >= 500


def _route_options(provider):
    """Options every route gives this provider (they may name other streams)."""
    return [
        route.options[provider.name]
        for route in conf.routes().values()
        if provider.name in route.options
    ]


def _postmark_streams(provider):
    """Every stream this provider is used with; suppressions are per stream."""
    streams = []
    default = verify._setting(provider, "message_stream", "Postmark", {}, default="outbound")
    for options in [{}, *_route_options(provider)]:
        stream = (options.get("esp_extra") or {}).get("MessageStream")
        stream = stream or (options.get("connection") or {}).get("message_stream")
        stream = stream or default
        if stream not in streams:
            streams.append(stream)
    return streams


def _postmark(provider):
    token = verify._setting(provider, "server_token", "Postmark", {})
    base = verify._base_url(provider, "Postmark", {}, "https://api.postmarkapp.com/")
    headers = {
        "Accept": "application/json",
        "Content-Type": "application/json",
        "X-Postmark-Server-Token": token,
        "User-Agent": USER_AGENT,
    }
    return base, headers


def _postmark_change(provider, email, timeout, suffix, good):
    base, headers = _postmark(provider)
    problems = []
    for stream in _postmark_streams(provider):
        response = verify.http(
            "POST",
            f"{base}message-streams/{quote(stream, safe='')}/suppressions{suffix}",
            json={"Suppressions": [{"EmailAddress": email}]},
            headers=headers,
            timeout=timeout,
        )
        if _temporary(response.status_code):
            return RETRY, f"{stream}: HTTP {response.status_code}"
        if response.status_code != 200:
            problems.append(f"{stream}: HTTP {response.status_code}")
            continue
        for item in response.json().get("Suppressions") or []:
            if item.get("Status") != good:
                # Postmark never lets a spam complaint be removed.
                problems.append(f"{stream}: {item.get('Message') or item.get('Status')}")
    if problems:
        return FAILED, "; ".join(problems)
    return DONE, ""


def _resend(provider):
    key = verify._setting(provider, "api_key", "Resend", {})
    base = verify._base_url(provider, "Resend", {}, "https://api.resend.com/")
    headers = {
        "Authorization": f"Bearer {key}",
        "Accept": "application/json",
        "User-Agent": USER_AGENT,
    }
    return base, headers


def _sendgrid(provider):
    key = verify._setting(provider, "api_key", "SendGrid", {})
    base = verify._base_url(provider, "SendGrid", {}, "https://api.sendgrid.com/v3/")
    headers = {
        "Authorization": f"Bearer {key}",
        "Accept": "application/json",
        "User-Agent": USER_AGENT,
    }
    return base, headers


def _remove(provider, email, timeout):
    if provider.esp == "postmark":
        return _postmark_change(provider, email, timeout, "/delete", "Deleted")
    if provider.esp == "resend":
        base, headers = _resend(provider)
        response = verify.http(
            "DELETE",
            f"{base}suppressions/{quote(email, safe='@')}",
            headers=headers,
            timeout=timeout,
        )
        if _temporary(response.status_code):
            return RETRY, f"HTTP {response.status_code}"
        # Not on their list is as good as removed.
        if response.status_code in (200, 204, 404):
            return DONE, ""
        return FAILED, f"HTTP {response.status_code}"
    base, headers = _sendgrid(provider)
    problems = []
    for name in SENDGRID_REMOVABLE:
        response = verify.http(
            "DELETE",
            f"{base}suppression/{name}/{quote(email, safe='@')}",
            headers=headers,
            timeout=timeout,
        )
        if _temporary(response.status_code):
            return RETRY, f"{name}: HTTP {response.status_code}"
        if response.status_code not in (200, 204, 404):
            problems.append(f"{name}: HTTP {response.status_code}")
    if problems:
        return FAILED, "; ".join(problems)
    return DONE, ""


def _add(provider, email, timeout):
    if provider.esp == "postmark":
        return _postmark_change(provider, email, timeout, "", "Suppressed")
    if provider.esp == "resend":
        base, headers = _resend(provider)
        response = verify.http(
            "POST",
            f"{base}suppressions",
            json={"email": email},
            headers=headers,
            timeout=timeout,
        )
    else:
        # SendGrid only accepts manual additions as a global unsubscribe.
        base, headers = _sendgrid(provider)
        response = verify.http(
            "POST",
            f"{base}asm/suppressions/global",
            json={"recipient_emails": [email]},
            headers=headers,
            timeout=timeout,
        )
    if _temporary(response.status_code):
        return RETRY, f"HTTP {response.status_code}"
    if response.status_code in (200, 201):
        return DONE, ""
    return FAILED, f"HTTP {response.status_code}"


def _guarded(operation, provider, email, timeout):
    if provider is None or getattr(provider, "esp", "") not in SUPPORTED:
        return DONE, "provider has no suppression API"
    try:
        return operation(provider, email, timeout)
    except requests.RequestException as exc:
        return RETRY, f"{type(exc).__name__}: {exc}"
    except (ImproperlyConfigured, ValueError) as exc:
        return FAILED, f"{type(exc).__name__}: {exc}"


def remove(provider, email, timeout=None):
    """Take an address off the provider's own suppression lists."""
    return _guarded(_remove, provider, email, timeout)


def add(provider, email, timeout=None):
    """Put an address on the provider's suppression list."""
    return _guarded(_add, provider, email, timeout)


def listing(provider, timeout=None):
    """Yield (email, reason, detail) for what the provider has suppressed."""
    if provider.esp == "postmark":
        base, headers = _postmark(provider)
        for stream in _postmark_streams(provider):
            response = verify.http(
                "GET",
                f"{base}message-streams/{quote(stream, safe='')}/suppressions/dump",
                headers=headers,
                timeout=timeout,
            )
            response.raise_for_status()
            for item in response.json().get("Suppressions") or []:
                reason = POSTMARK_REASONS.get(item.get("SuppressionReason"))
                if reason is None:
                    # A recipient's own unsubscribe is a preference, not ours.
                    if item.get("Origin") == "Recipient":
                        continue
                    reason = "manual"
                yield item.get("EmailAddress"), reason, {"stream": stream, **item}
    elif provider.esp == "resend":
        base, headers = _resend(provider)
        after = None
        while True:
            params = {"limit": 100}
            if after:
                params["after"] = after
            response = verify.http(
                "GET", f"{base}suppressions", params=params, headers=headers, timeout=timeout
            )
            response.raise_for_status()
            body = response.json()
            items = body.get("data") or []
            for item in items:
                reason = RESEND_REASONS.get(item.get("origin"), "manual")
                yield item.get("email"), reason, item
            if not items or not body.get("has_more"):
                return
            after = items[-1].get("id")
    elif provider.esp == "sendgrid":
        base, headers = _sendgrid(provider)
        for name, reason in SENDGRID_IMPORTABLE.items():
            offset = 0
            while True:
                response = verify.http(
                    "GET",
                    f"{base}suppression/{name}",
                    params={"limit": 500, "offset": offset},
                    headers=headers,
                    timeout=timeout,
                )
                response.raise_for_status()
                items = response.json() or []
                for item in items:
                    yield item.get("email"), reason, {"list": name, **item}
                if len(items) < 500:
                    break
                offset += 500
