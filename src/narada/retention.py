"""Retention: what is deleted, and when, once a message is finished."""

import logging
from datetime import timedelta

from django.core.files.storage import default_storage

from . import clock, conf
from .models import Attempt, Delivery, DeliveryEvent, MailingRecord, Message

logger = logging.getLogger("narada")


def purge_body(message):
    """Delete the body and the stored attachments of one message."""
    for item in message.attachments or []:
        try:
            default_storage.delete(item["path"])
        except Exception:  # a missing file must not stop the purge
            logger.warning("narada: could not delete attachment %s", item.get("path"))
    Message.objects.filter(pk=message.pk).update(
        body=None, attachments=[], body_purged_at=clock.now()
    )
    if message.is_template:
        # The values of each recipient are part of the body.
        Delivery.objects.filter(message=message).update(variables=None)


def finalize_message(message_id):
    """Mark a message finished once none of its deliveries is live."""
    live = Delivery.objects.filter(
        message_id=message_id, state__in=Delivery.LIVE_STATES
    ).exists()
    if live:
        return
    has_error = Delivery.objects.filter(
        message_id=message_id, state__in=Delivery.ERROR_STATES
    ).exists()
    updated = Message.objects.filter(pk=message_id, finished_at__isnull=True).update(
        finished_at=clock.now(), finished_ok=not has_error
    )
    if not updated or has_error:
        return
    message = Message.objects.get(pk=message_id)
    route = conf.get_route(message.route, fallback=True)
    if conf.seconds(route.setting("RETENTION")["BODY_ON_SUCCESS"]) == 0:
        purge_body(message)


def _scopes():
    """Yield (queryset filter for messages, retention dict) per route."""
    declared = conf.routes()
    for name, route in declared.items():
        yield {"route": name}, route.setting("RETENTION")
    yield {"exclude_routes": list(declared)}, conf.get("RETENTION")


def _messages(scope):
    queryset = Message.objects.filter(finished_at__isnull=False)
    if "route" in scope:
        return queryset.filter(route=scope["route"])
    return queryset.exclude(route__in=scope["exclude_routes"])


def _cutoff(value):
    limit = conf.seconds(value)
    if limit is None:
        return None
    return clock.now() - timedelta(seconds=limit)


def purge():
    """Apply every retention rule; safe to run at any time and concurrently."""
    counts = {"bodies": 0, "raw": 0, "events": 0, "records": 0}
    for scope, retention in _scopes():
        messages = _messages(scope)
        for ok, key in ((True, "BODY_ON_SUCCESS"), (False, "BODY_ON_ERROR")):
            cutoff = _cutoff(retention[key])
            if cutoff is None:
                continue
            stale = messages.filter(
                finished_ok=ok, body_purged_at__isnull=True, finished_at__lte=cutoff
            )
            for message in stale.iterator():
                purge_body(message)
                counts["bodies"] += 1
        cutoff = _cutoff(retention["PROVIDER_RAW"])
        if cutoff is not None:
            old = messages.filter(finished_at__lte=cutoff).values("pk")
            counts["raw"] += Attempt.objects.filter(
                delivery__message__in=old, response_raw__isnull=False
            ).update(response_raw=None)
            Delivery.objects.filter(message__in=old).exclude(
                outcome_raw__isnull=True, error__isnull=True
            ).update(outcome_raw=None, error=None)
            counts["raw"] += DeliveryEvent.objects.filter(
                delivery__message__in=old, raw__isnull=False
            ).update(raw=None)
        cutoff = _cutoff(retention["EVENTS"])
        if cutoff is not None:
            routes_filter = (
                {"delivery__message__route": scope["route"]} if "route" in scope else {}
            )
            events = DeliveryEvent.objects.filter(created_at__lte=cutoff, **routes_filter)
            if "exclude_routes" in scope:
                events = events.exclude(delivery__message__route__in=scope["exclude_routes"])
            counts["events"] += events.delete()[0]
        cutoff = _cutoff(retention["RECORDS"])
        if cutoff is not None:
            for message in messages.filter(finished_at__lte=cutoff).iterator():
                if message.body_purged_at is None:
                    purge_body(message)
                message.delete()
                counts["records"] += 1
            # A mailing goes once the last of its variants is gone.
            MailingRecord.objects.filter(
                messages__isnull=True, created_at__lte=cutoff
            ).delete()
    return counts


def purge_address(address):
    """Erase one address from the log, whatever the retention periods say."""
    address = address.strip().lower()
    deliveries = Delivery.objects.filter(recipient__iexact=address)
    message_ids = set(deliveries.values_list("message_id", flat=True))
    for message in Message.objects.filter(pk__in=message_ids):
        if message.body_purged_at is None:
            purge_body(message)
    Attempt.objects.filter(delivery__in=deliveries).update(
        response_raw=None, error_detail=""
    )
    DeliveryEvent.objects.filter(delivery__in=deliveries).delete()
    DeliveryEvent.objects.filter(recipient=address).delete()
    count = deliveries.update(
        recipient="", outcome_raw=None, error=None, state_reason="", variables=None
    )
    # The address may also be a copy on messages sent to somebody else.
    for message in Message.objects.exclude(cc=[], bcc=[]).iterator():
        cc = [a for a in message.cc if a.strip().lower() != address]
        bcc = [a for a in message.bcc if a.strip().lower() != address]
        if cc != message.cc or bcc != message.bcc:
            Message.objects.filter(pk=message.pk).update(cc=cc, bcc=bcc)
            count += 1
    return count
