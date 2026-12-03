import logging
import sys
import types

import pytest
from django.core import mail

from narada import Envelope, events, suppression
from narada.mailer import process_due, send
from narada.models import DailyStat, Delivery
from narada.notifiers import EmailNotifier
from narada.providers.simulated import SimulatedProvider

from .conftest import narada_settings

pytestmark = pytest.mark.django_db(transaction=True)

SEEN = []


def recorder(name, **details):
    SEEN.append((name, details))


class Collector:
    """Notifier class configured from settings with its own options."""

    def __init__(self, label="x"):
        self.label = label

    def __call__(self, name, **details):
        SEEN.append((self.label, name))


@pytest.fixture(autouse=True)
def _clear():
    SEEN.clear()
    yield
    SEEN.clear()


def envelope(**kwargs):
    values = {"to": ["ana@example.com"], "subject": "Hello", "text": "Body"}
    values.update(kwargs)
    return Envelope(**values)


def names():
    return [name for name, _ in SEEN]


def test_failover_cut_and_recovery_are_named_events(settings, moving_clock):
    settings.NARADA = narada_settings(
        NOTIFIERS=[recorder], BREAKER={"FAILURES": 1, "COOLDOWN": 60}
    )
    SimulatedProvider.script("p1", "provider_error")
    send(envelope())
    assert names() == ["provider_cut", "failover_used"]
    assert SEEN[1][1]["skipped"] == ["p1"]
    moving_clock.advance(61)
    send(envelope())
    assert names()[-1] == "provider_recovered"


def test_doubtful_resolved_and_unresolved(settings, moving_clock):
    settings.NARADA = narada_settings(NOTIFIERS=[recorder], VERIFY_DELAYS=[30])
    SimulatedProvider.script("p1", "doubtful", "doubtful")
    SimulatedProvider.script_verify("p1", True)
    send(envelope())
    moving_clock.advance(31)
    process_due()
    assert "doubtful_resolved" in names()
    SEEN.clear()
    send(envelope(to=["b@example.com"]))
    moving_clock.advance(31)
    process_due()
    assert names()[:2] == ["doubtful_unresolved", "failover_used"]


def test_notifier_can_ask_for_some_events_only(settings):
    settings.NARADA = narada_settings(
        NOTIFIERS=[
            {"class": "tests.test_events.Collector", "label": "sup", "events": ["suppression_added"]},
            {"class": "tests.test_events.Collector", "label": "all"},
        ]
    )
    suppression.suppress("ana@example.com")
    suppression.unsuppress("ana@example.com", push=False)
    assert SEEN == [("sup", "suppression_added"), ("all", "suppression_added"), ("all", "suppression_removed")]


def test_a_broken_notifier_does_not_break_the_send(settings):
    def broken(name, **details):
        raise RuntimeError("boom")

    settings.NARADA = narada_settings(NOTIFIERS=[broken, recorder])
    SimulatedProvider.script("p1", "provider_error")
    assert send(envelope()).ok
    assert "failover_used" in names()


def test_only_problems_reach_the_error_callback(settings):
    errors = []
    settings.NARADA = narada_settings(
        NOTIFIERS=[recorder], ON_ERROR=lambda name, **kw: errors.append(name)
    )
    SimulatedProvider.script("p1", "provider_error", "message_error")
    send(envelope())
    send(envelope())
    assert "failover_used" in names() and "delivery_failed" in names()
    assert errors == ["delivery_failed"]


def test_default_notifier_logs(settings, caplog):
    settings.NARADA = narada_settings()
    with caplog.at_level(logging.INFO, logger="narada.events"):
        events.emit("provider_cut", provider="p1")
        events.emit("failover_used", provider="p2")
    levels = {record.getMessage().split(":")[0]: record.levelname for record in caplog.records}
    assert levels == {"provider_cut": "ERROR", "failover_used": "INFO"}


def test_email_notifier_uses_django_mail_not_narada(settings):
    EmailNotifier(recipients=["ops@example.com"])("provider_cut", provider="p1")
    assert mail.outbox[0].subject == "[narada] provider_cut"
    assert mail.outbox[0].to == ["ops@example.com"]
    assert "provider: p1" in mail.outbox[0].body
    assert Delivery.objects.count() == 0


def test_high_bounce_rate_is_reported_once_a_day(settings, moving_clock):
    settings.NARADA = narada_settings(
        NOTIFIERS=[recorder], BOUNCE_RATE={"THRESHOLD": 0.05, "MIN_SENT": 10}
    )
    send(envelope())
    DailyStat.objects.filter(provider="p1").update(sent=100, bounced=6)
    process_due()
    process_due()
    assert names().count("bounce_rate_high") == 1
    details = [d for n, d in SEEN if n == "bounce_rate_high"][0]
    assert (details["provider"], details["rate"]) == ("p1", 0.06)


def test_low_volume_or_low_rate_is_not_reported(settings):
    settings.NARADA = narada_settings(NOTIFIERS=[recorder])
    send(envelope())
    DailyStat.objects.filter(provider="p1").update(sent=50, bounced=40)
    process_due()
    DailyStat.objects.filter(provider="p1").update(sent=1000, bounced=10)
    process_due()
    assert "bounce_rate_high" not in names()


# ------------------------------------------------------------ queue adapters


def test_async_send_wakes_the_rq_queue_when_configured(settings, monkeypatch):
    enqueued = []

    class FakeQueue:
        def __init__(self, name):
            self.name = name

        def enqueue(self, func):
            enqueued.append((self.name, func.__name__))

    fake = types.SimpleNamespace(get_queue=lambda name: FakeQueue(name))
    monkeypatch.setitem(sys.modules, "django_rq", fake)
    settings.NARADA = narada_settings(
        QUEUE="narada.queues.RQQueue", QUEUE_OPTIONS={"queue": "email"}
    )
    result = send(envelope(), sync=False)
    assert enqueued == [("email", "process_due_job")]
    assert result.states == {"ana@example.com": "pending"}


def test_a_queue_that_fails_does_not_lose_the_message(settings):
    class Broken:
        def wake(self):
            raise RuntimeError("redis is down")

    settings.NARADA = narada_settings(QUEUE=Broken)
    send(envelope(), sync=False)
    assert process_due()["sent"] == 1


def test_queue_job_runs_the_sweep(settings):
    from narada.tasks import process_due_job

    settings.NARADA = narada_settings()
    send(envelope(), sync=False)
    assert process_due_job()["sent"] == 1
