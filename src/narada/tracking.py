"""Delivery events from provider webhooks, as normalized by anymail."""

import logging
import uuid

from django.db import IntegrityError, transaction

from . import clock, stats, suppression
from .models import Delivery, DeliveryEvent
from .signals import delivery_event_received

logger = logging.getLogger("narada")

# Later, more serious outcomes are never replaced by weaker ones.
_OUTCOME_RANK = {
    "": 0,
    "queued": 1,
    "sent": 1,
    "deferred": 2,
    "delivered": 3,
    "failed": 4,
    "rejected": 4,
    "bounced": 5,
    "complained": 6,
}
# Events that describe engagement, not the fate of the delivery.
_NOT_AN_OUTCOME = {"opened", "clicked", "unsubscribed", "subscribed", "unknown", "autoresponded"}
_COUNTERS = {"delivered": "delivered", "bounced": "bounced", "complained": "complained"}
# Reject reasons that say the address itself is bad (a block does not).
_ADDRESS_REASONS = {"bounced", "invalid", "spam"}


def _find_delivery(event):
    metadata = getattr(event, "metadata", None) or {}
    correlation_id = metadata.get("narada_id") if isinstance(metadata, dict) else None
    try:
        correlation_id = uuid.UUID(str(correlation_id)) if correlation_id else None
    except ValueError:
        # Somebody else's metadata, or a forged value: not ours.
        correlation_id = None
    if correlation_id:
        found = (
            Delivery.objects.select_related("message")
            .filter(correlation_id=correlation_id)
            .first()
        )
        if found is not None:
            return found
    message_id = getattr(event, "message_id", None)
    if message_id:
        return (
            Delivery.objects.select_related("message")
            .filter(provider_message_id=str(message_id))
            .first()
        )
    return None


def _suppression_reason(event_type, reject_reason):
    """Which suppression an event deserves, if any."""
    if event_type == "complained":
        return suppression.Reason.COMPLAINT
    if event_type == "bounced" and (reject_reason or "bounced") in _ADDRESS_REASONS:
        return suppression.Reason.BOUNCE
    if event_type == "rejected" and reject_reason in _ADDRESS_REASONS:
        return suppression.Reason.REJECTED
    return None


def _json_safe(value):
    """Provider payloads are JSON already, but never trust that blindly."""
    import json

    try:
        json.dumps(value)
        return value
    except (TypeError, ValueError):
        return {"repr": repr(value)}


def handle_tracking_event(sender, event, esp_name, **kwargs):
    """Receiver of anymail's tracking signal."""
    delivery = _find_delivery(event)
    if delivery is None:
        # Not one of ours (or already purged): nothing to record.
        return None
    provider = delivery.provider or esp_name.lower()
    event_type = str(getattr(event, "event_type", "") or "unknown")
    reject_reason = str(getattr(event, "reject_reason", "") or "")
    recipient = suppression.normalize(getattr(event, "recipient", "") or "")
    event_id = str(getattr(event, "event_id", "") or "")
    now = clock.now()
    raw = _json_safe(getattr(event, "esp_event", None))

    try:
        with transaction.atomic():
            DeliveryEvent.objects.create(
                delivery=delivery,
                provider=provider,
                event_type=event_type,
                reject_reason=reject_reason,
                event_id=event_id[:255],
                recipient=recipient,
                description=str(getattr(event, "description", "") or ""),
                mta_response=str(getattr(event, "mta_response", "") or ""),
                occurred_at=getattr(event, "timestamp", None),
                raw=raw,
                created_at=now,
            )
    except IntegrityError:
        # The provider retried a webhook we had already stored.
        return None

    own = suppression.normalize(delivery.recipient)
    about_recipient = not recipient or recipient == own
    outcome = delivery.outcome
    if about_recipient and event_type not in _NOT_AN_OUTCOME:
        if _OUTCOME_RANK.get(event_type, 0) >= _OUTCOME_RANK.get(delivery.outcome, 0):
            outcome = event_type
            Delivery.objects.filter(pk=delivery.pk).update(
                outcome=outcome, outcome_raw=raw, outcome_at=now, updated_at=now
            )
        counter = _COUNTERS.get(event_type)
        if counter:
            stats.bump(provider, delivery.message.route, **{counter: 1})

    reason = _suppression_reason(event_type, reject_reason)
    if reason is not None:
        suppression.suppress(
            recipient or own,
            reason=reason,
            source=provider,
            note=f"{event_type} reported by {provider}",
            detail={"correlation_id": str(delivery.correlation_id), "event_id": event_id},
        )

    payload = {
        "correlation_id": str(delivery.correlation_id),
        "event_type": event_type,
        "reject_reason": reject_reason,
        "outcome": outcome,
        "provider": provider,
        "recipient": recipient or own,
        "message_id": str(delivery.message.uid),
        "reference": delivery.reference or delivery.message.reference,
        "occurred_at": getattr(event, "timestamp", None),
    }
    transaction.on_commit(
        lambda: delivery_event_received.send_robust(sender=Delivery, **payload)
    )
    return event_type
