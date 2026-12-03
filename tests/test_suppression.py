import pytest
from anymail.signals import AnymailTrackingEvent, tracking

from narada import Envelope, suppression
from narada.mailer import process_due, send
from narada.models import DailyStat, Delivery, DeliveryEvent, Message, Suppression
from narada.providers.simulated import SimulatedProvider

pytestmark = pytest.mark.django_db

State = Delivery.State


def envelope(**kwargs):
    values = {"to": ["ana@example.com"], "subject": "Hello", "text": "Body"}
    values.update(kwargs)
    return Envelope(**values)


def webhook(delivery, event_type, esp_name="Postmark", **kwargs):
    """Deliver a tracking event the way an anymail webhook view would."""
    values = {
        "event_type": event_type,
        "metadata": {"narada_id": str(delivery.correlation_id)},
        "recipient": delivery.recipient,
        "esp_event": {"RecordType": event_type},
    }
    values.update(kwargs)
    tracking.send(sender=object, event=AnymailTrackingEvent(**values), esp_name=esp_name)


# ------------------------------------------------------------------ the list


def test_suppress_and_unsuppress_keep_reason_source_and_actor(two_providers):
    assert suppression.suppress(
        "Ana@Example.com", reason="manual", source="application", actor="roman", note="asked"
    )
    assert not suppression.suppress("ana@example.com")
    row = suppression.get("ana@example.com")
    assert (row.reason, row.source, row.actor, row.note) == (
        "manual",
        "application",
        "roman",
        "asked",
    )
    assert suppression.is_suppressed(" ANA@example.com ")
    assert suppression.unsuppress("ana@example.com", actor="roman", note="fixed mailbox")
    assert not suppression.is_suppressed("ana@example.com")
    row.refresh_from_db()
    assert (row.active, row.removed_by, row.removed_note) == (False, "roman", "fixed mailbox")
    assert not suppression.unsuppress("ana@example.com")
    # Suppressing again revives the same record.
    assert suppression.suppress("ana@example.com", reason="bounce", source="postmark")
    assert Suppression.objects.count() == 1
    assert suppression.get("ana@example.com").reason == "bounce"


@pytest.mark.django_db(transaction=True)
def test_changes_are_announced(two_providers):
    from narada.signals import suppression_changed

    seen = []

    def receiver(sender, **kwargs):
        seen.append((kwargs["email"], kwargs["action"], kwargs["reason"]))

    suppression_changed.connect(receiver)
    try:
        suppression.suppress("ana@example.com", reason="bounce", source="resend")
        suppression.unsuppress("ana@example.com")
    finally:
        suppression_changed.disconnect(receiver)
    assert seen == [
        ("ana@example.com", "added", "bounce"),
        ("ana@example.com", "removed", "bounce"),
    ]


# --------------------------------------------------------------- before send


def test_suppressed_recipient_is_never_handed_to_a_provider(two_providers):
    suppression.suppress("ana@example.com")
    result = send(envelope(to=["ANA@example.com", "ok@example.com"], urgent=True))
    assert result.states == {"ANA@example.com": State.SUPPRESSED, "ok@example.com": State.SENT}
    assert [item[1].to for item in SimulatedProvider.sent] == ["ok@example.com"]
    assert DailyStat.objects.get(provider="").suppressed == 1


def test_suppressed_copies_are_dropped_and_noted(two_providers):
    suppression.suppress("copy@example.com")
    suppression.suppress("hidden@example.com")
    send(
        envelope(
            cc=["copy@example.com", "fine@example.com"], bcc=["hidden@example.com"]
        )
    )
    outgoing = SimulatedProvider.sent[0][1]
    assert outgoing.cc == ["fine@example.com"] and outgoing.bcc == []
    assert Message.objects.get().dropped_copies == ["copy@example.com", "hidden@example.com"]


def test_copies_travel_with_the_first_delivery_that_is_sent(two_providers):
    suppression.suppress("first@example.com")
    send(envelope(to=["first@example.com", "second@example.com"], cc=["c@example.com"]))
    outgoing = SimulatedProvider.sent[0][1]
    assert (outgoing.to, outgoing.cc) == ("second@example.com", ["c@example.com"])


def test_all_recipients_suppressed_finishes_the_message(two_providers):
    suppression.suppress("ana@example.com")
    result = send(envelope())
    assert result.states == {"ana@example.com": State.SUPPRESSED}
    assert SimulatedProvider.sent == []
    assert Message.objects.get().finished_at is not None


def test_address_suppressed_while_pending_is_not_sent_later(two_providers):
    send(envelope(), sync=False)
    suppression.suppress("ana@example.com", reason="bounce", source="resend")
    process_due()
    assert Delivery.objects.get().state == State.SUPPRESSED
    assert SimulatedProvider.sent == []


def test_recipient_rejected_by_one_provider_blocks_it_for_all(two_providers):
    SimulatedProvider.script("p1", "recipient_rejected")
    send(envelope())
    row = suppression.get("ana@example.com")
    assert (row.reason, row.source, row.active) == ("rejected", "p1", True)
    SimulatedProvider.sent.clear()
    assert send(envelope()).states == {"ana@example.com": State.SUPPRESSED}
    assert SimulatedProvider.sent == []


# ------------------------------------------------------------------ webhooks


def test_delivered_event_sets_the_outcome_and_keeps_the_raw_payload(two_providers):
    send(envelope())
    delivery = Delivery.objects.get()
    webhook(delivery, "delivered", event_id="e1")
    delivery.refresh_from_db()
    assert delivery.state == State.SENT
    assert delivery.outcome == "delivered"
    assert delivery.outcome_raw == {"RecordType": "delivered"}
    event = DeliveryEvent.objects.get()
    assert (event.provider, event.event_type, event.raw) == (
        "p1",
        "delivered",
        {"RecordType": "delivered"},
    )
    assert DailyStat.objects.get(provider="p1").delivered == 1
    assert not suppression.is_suppressed("ana@example.com")


def test_a_webhook_retry_is_stored_once(two_providers):
    send(envelope())
    delivery = Delivery.objects.get()
    webhook(delivery, "delivered", event_id="same")
    webhook(delivery, "delivered", event_id="same")
    assert DeliveryEvent.objects.count() == 1
    assert DailyStat.objects.get(provider="p1").delivered == 1


def test_hard_bounce_suppresses_the_address_for_every_provider(two_providers):
    send(envelope())
    delivery = Delivery.objects.get()
    webhook(delivery, "bounced", reject_reason="bounced", event_id="b1")
    delivery.refresh_from_db()
    assert delivery.state == State.SENT and delivery.outcome == "bounced"
    row = suppression.get("ana@example.com")
    assert (row.reason, row.source) == ("bounce", "p1")
    assert DailyStat.objects.get(provider="p1").bounced == 1


def test_complaint_suppresses_and_a_block_does_not(two_providers):
    send(envelope(to=["a@example.com", "b@example.com"]))
    first, second = Delivery.objects.order_by("pk")
    webhook(first, "complained", reject_reason="spam")
    webhook(second, "bounced", reject_reason="blocked")
    assert suppression.get("a@example.com").reason == "complaint"
    assert not suppression.is_suppressed("b@example.com")
    second.refresh_from_db()
    assert second.outcome == "bounced"


def test_provider_dropping_a_suppressed_address_is_mirrored(two_providers):
    send(envelope())
    webhook(Delivery.objects.get(), "rejected", reject_reason="bounced", esp_name="SendGrid")
    assert suppression.get("ana@example.com").reason == "rejected"


def test_a_late_weaker_event_does_not_replace_the_outcome(two_providers):
    send(envelope())
    delivery = Delivery.objects.get()
    webhook(delivery, "bounced", reject_reason="bounced")
    webhook(delivery, "delivered")
    webhook(delivery, "opened")
    delivery.refresh_from_db()
    assert delivery.outcome == "bounced"
    assert DeliveryEvent.objects.count() == 3


def test_event_matched_by_provider_message_id_without_metadata(two_providers):
    send(envelope())
    delivery = Delivery.objects.get()
    webhook(delivery, "delivered", metadata={}, message_id=delivery.provider_message_id)
    delivery.refresh_from_db()
    assert delivery.outcome == "delivered"


def test_event_for_an_unknown_message_is_ignored(two_providers):
    send(envelope())
    event = AnymailTrackingEvent(event_type="bounced", metadata={"narada_id": "nope"})
    tracking.send(sender=object, event=event, esp_name="Resend")
    assert DeliveryEvent.objects.count() == 0


def test_event_about_a_copy_suppresses_the_copy_not_the_recipient(two_providers):
    send(envelope(cc=["copy@example.com"]))
    delivery = Delivery.objects.get()
    webhook(delivery, "bounced", reject_reason="bounced", recipient="copy@example.com")
    delivery.refresh_from_db()
    assert delivery.outcome == ""
    assert suppression.is_suppressed("copy@example.com")
    assert not suppression.is_suppressed("ana@example.com")


@pytest.mark.django_db(transaction=True)
def test_events_reach_the_application_signal(two_providers):
    from narada.signals import delivery_event_received

    seen = []

    def receiver(sender, **kwargs):
        seen.append((kwargs["event_type"], kwargs["outcome"], kwargs["reference"]))

    delivery_event_received.connect(receiver)
    try:
        send(envelope(reference="log-3"))
        webhook(Delivery.objects.get(), "delivered")
    finally:
        delivery_event_received.disconnect(receiver)
    assert seen == [("delivered", "delivered", "log-3")]


def test_events_are_purged_by_their_own_retention(two_providers, moving_clock):
    send(envelope())
    webhook(Delivery.objects.get(), "delivered")
    moving_clock.advance(31 * 86400)
    process_due()
    assert DeliveryEvent.objects.get().raw is None
    moving_clock.advance(60 * 86400)
    process_due()
    assert DeliveryEvent.objects.count() == 0
    assert Suppression.objects.count() == 0
