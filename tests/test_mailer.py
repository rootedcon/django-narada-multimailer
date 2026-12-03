import pytest
from django.core import mail
from django.core.exceptions import ImproperlyConfigured
from django.core.files.storage import default_storage

from narada import Attachment, Block, Envelope, Rewrite, heartbeat
from narada.mailer import NaradaMultiMailer, changed_since, get_delivery, process_due, send
from narada.models import Attempt, DailyStat, Delivery, Message, ProviderState
from narada.providers.simulated import SimulatedProvider

from .conftest import SIMULATED, narada_settings

pytestmark = pytest.mark.django_db

State = Delivery.State


def envelope(**kwargs):
    values = {"to": ["ana@example.com"], "subject": "Hello", "text": "Body"}
    values.update(kwargs)
    return Envelope(**values)


def sent_names():
    return [name for name, _, _ in SimulatedProvider.sent]


# ---------------------------------------------------------------- defaults


def test_zero_configuration_sends_through_the_django_backend():
    result = send(envelope())
    assert result.ok
    assert result.deliveries[0].provider == "default"
    assert len(mail.outbox) == 1
    assert mail.outbox[0].to == ["ana@example.com"]
    assert mail.outbox[0].extra_headers["X-Narada-Id"] == result.deliveries[0].correlation_id


def test_named_route_that_does_not_exist_is_an_error(two_providers):
    with pytest.raises(ImproperlyConfigured):
        send(envelope(route="nope"))
    assert Message.objects.count() == 0


def test_envelope_without_route_uses_the_default_route(two_providers):
    result = send(envelope())
    assert result.ok
    assert Message.objects.get().route == "default"
    assert sent_names() == ["p1"]


def test_route_with_undeclared_provider_is_rejected(settings):
    settings.NARADA = narada_settings(ROUTES={"x": {"providers": ["ghost"]}})
    with pytest.raises(ImproperlyConfigured):
        send(envelope(route="x"))


# ---------------------------------------------------------------- failover


def test_failover_when_the_provider_did_not_accept(two_providers):
    SimulatedProvider.script("p1", "provider_error")
    result = send(envelope())
    assert result.ok
    delivery = Delivery.objects.get()
    assert delivery.provider == "p2"
    assert delivery.attempts_count == 2
    assert [a.result for a in delivery.attempts.all()] == ["provider_error", "accepted"]
    assert DailyStat.objects.get(provider="p2").failovers == 1
    assert DailyStat.objects.get(provider="p1").attempt_errors == 1


def test_message_error_fails_without_failover(two_providers):
    SimulatedProvider.script("p1", "message_error")
    result = send(envelope())
    assert result.states == {"ana@example.com": State.FAILED}
    assert sent_names() == ["p1"]
    assert result.problems[0].reason == "simulated message_error"
    assert Delivery.objects.get().error["response"] == "{}"


@pytest.mark.django_db(transaction=True)
def test_recipient_rejected_is_suppressed_and_reported(settings):
    events = []
    settings.NARADA = narada_settings(ON_ERROR=lambda event, **kw: events.append(event))
    SimulatedProvider.script("p1", "recipient_rejected")
    result = send(envelope())
    assert result.states == {"ana@example.com": State.SUPPRESSED}
    assert sent_names() == ["p1"]
    assert events == ["recipient_rejected"]


def test_account_error_fails_over_and_cuts_the_provider_at_once(settings):
    events = []
    settings.NARADA = narada_settings(
        ON_ERROR=lambda event, **kw: events.append((event, kw.get("provider")))
    )
    SimulatedProvider.script("p1", "account_error")
    assert send(envelope()).ok
    assert ("provider_account_error", "p1") in events
    assert ("provider_cut", "p1") in events
    assert ProviderState.objects.get(name="p1").open_until is not None
    # The next message does not even try the cut provider.
    SimulatedProvider.sent.clear()
    assert send(envelope()).ok
    assert sent_names() == ["p2"]


def test_account_cooldown_doubles_and_the_probe_reopens(settings, moving_clock):
    settings.NARADA = narada_settings()
    SimulatedProvider.script("p1", "account_error", "account_error")
    send(envelope())
    first = ProviderState.objects.get(name="p1")
    first_cooldown = (first.open_until - moving_clock.now()).total_seconds()
    moving_clock.advance(901)
    send(envelope())
    second = ProviderState.objects.get(name="p1")
    assert second.account_strikes == 2
    second_cooldown = (second.open_until - moving_clock.now()).total_seconds()
    assert second_cooldown > first_cooldown * 1.9


def test_breaker_opens_after_consecutive_failures_and_recovers(settings, moving_clock):
    settings.NARADA = narada_settings(BREAKER={"FAILURES": 2, "COOLDOWN": 60})
    SimulatedProvider.script("p1", "provider_error", "provider_error")
    send(envelope())
    assert ProviderState.objects.get(name="p1").open_until is None
    send(envelope())
    assert ProviderState.objects.get(name="p1").open_until is not None
    SimulatedProvider.sent.clear()
    send(envelope())
    assert sent_names() == ["p2"]
    # After the cooldown one probe goes through and closes the breaker.
    moving_clock.advance(61)
    SimulatedProvider.sent.clear()
    assert send(envelope()).ok
    assert sent_names() == ["p1"]
    state = ProviderState.objects.get(name="p1")
    assert state.open_until is None and state.consecutive_failures == 0


def test_unsupported_tries_the_next_provider_without_counting_a_failure(two_providers):
    SimulatedProvider.script("p1", "unsupported")
    assert send(envelope()).ok
    assert sent_names() == ["p1", "p2"]
    assert not ProviderState.objects.filter(name="p1").exists()


def test_capability_filter_skips_a_provider_that_cannot_send_it(settings):
    settings.NARADA = {
        "PROVIDERS": {
            "small": {"class": SIMULATED, "max_size": 10},
            "big": {"class": SIMULATED},
        }
    }
    assert send(envelope(text="x" * 100)).ok
    assert sent_names() == ["big"]


def test_fails_when_no_provider_of_the_route_can_send_it(settings):
    settings.NARADA = {"PROVIDERS": {"small": {"class": SIMULATED, "max_size": 10}}}
    result = send(envelope(text="x" * 100))
    assert result.states == {"ana@example.com": State.FAILED}
    assert sent_names() == []


# ---------------------------------------------------------------- policies


def test_cheapest_available_orders_by_declared_cost(settings):
    settings.NARADA = narada_settings(
        ROUTES={"bulk": {"providers": ["p1", "p2"], "policy": "cheapest_available"}}
    )
    send(envelope(route="bulk"))
    assert sent_names() == ["p2"]


def test_weighted_with_zero_weight_never_picks_that_provider_first(settings):
    settings.NARADA = narada_settings(
        ROUTES={
            "w": {
                "providers": ["p1", "p2"],
                "policy": "weighted",
                "weights": {"p1": 0, "p2": 1},
            }
        }
    )
    for _ in range(5):
        send(envelope(route="w"))
    assert set(sent_names()) == {"p2"}


def test_route_options_reach_the_provider(settings):
    settings.NARADA = narada_settings(
        ROUTES={
            "bulk": {
                "providers": ["p1"],
                "options": {"p1": {"esp_extra": {"MessageStream": "broadcast"}}},
            }
        }
    )
    send(envelope(route="bulk"))
    assert SimulatedProvider.sent[0][1].options == {
        "esp_extra": {"MessageStream": "broadcast"}
    }


def test_send_many_keeps_one_provider_for_the_whole_batch(settings):
    settings.NARADA = narada_settings(
        ROUTES={"default": {"providers": ["p1", "p2"], "policy": "cheapest_available"}}
    )
    mailer = NaradaMultiMailer()
    results = mailer.send_many(
        [envelope(to=[f"user{i}@example.com"]) for i in range(4)]
    )
    assert all(r.states for r in results)
    assert Delivery.objects.filter(state=State.PENDING).count() == 4
    assert set(Delivery.objects.values_list("preferred_provider", flat=True)) == {"p2"}
    summary = process_due()
    assert summary["sent"] == 4
    assert set(sent_names()) == {"p2"}


# ------------------------------------------------- retries, doubt, expiry


def test_all_providers_failing_schedules_a_retry_then_sends(two_providers, moving_clock):
    SimulatedProvider.script("p1", "provider_error")
    SimulatedProvider.script("p2", "provider_error")
    result = send(envelope())
    assert result.states == {"ana@example.com": State.PENDING}
    delivery = Delivery.objects.get()
    assert delivery.route_cycle == 1 and delivery.tried_providers == []
    # Not due yet.
    assert process_due()["processed"] == 0
    moving_clock.advance(61)
    assert process_due()["sent"] == 1
    assert Delivery.objects.get().state == State.SENT


@pytest.mark.django_db(transaction=True)
def test_delivery_expires_when_nothing_accepts_it(settings, moving_clock):
    events = []
    settings.NARADA = narada_settings(
        EXPIRES_AFTER=100, ON_ERROR=lambda event, **kw: events.append(event)
    )
    SimulatedProvider.script("p1", "provider_error")
    SimulatedProvider.script("p2", "provider_error")
    send(envelope())
    moving_clock.advance(101)
    assert process_due()["processed"] == 1
    assert Delivery.objects.get().state == State.EXPIRED
    assert "delivery_expired" in events
    assert Message.objects.get().finished_ok is False


def test_doubtful_send_is_not_resent_until_verification_runs_out(
    two_providers, moving_clock
):
    SimulatedProvider.script("p1", "doubtful")
    result = send(envelope())
    assert result.states == {"ana@example.com": State.DOUBTFUL}
    assert sent_names() == ["p1"]
    # Three checks (30 s, 60 s, 120 s) with no answer, then it goes elsewhere.
    moving_clock.advance(31)
    process_due()
    assert Delivery.objects.get().state == State.DOUBTFUL
    moving_clock.advance(31)
    process_due()
    assert Delivery.objects.get().state == State.DOUBTFUL
    assert sent_names() == ["p1"]
    moving_clock.advance(61)
    process_due()
    delivery = Delivery.objects.get()
    assert delivery.state == State.SENT and delivery.provider == "p2"
    assert sent_names() == ["p1", "p2"]


def test_doubtful_send_found_at_the_provider_is_marked_sent(two_providers, moving_clock):
    SimulatedProvider.script("p1", "doubtful")
    SimulatedProvider.script_verify("p1", True)
    send(envelope())
    moving_clock.advance(31)
    assert process_due()["sent"] == 1
    delivery = Delivery.objects.get()
    assert delivery.state == State.SENT and delivery.provider == "p1"
    assert sent_names() == ["p1"]


def test_unverifiable_send_can_wait_instead_of_resending(settings, moving_clock):
    settings.NARADA = narada_settings(ON_UNVERIFIABLE="wait", VERIFY_DELAYS=[30])
    SimulatedProvider.script("p1", "doubtful")
    send(envelope())
    moving_clock.advance(31)
    process_due()
    assert Delivery.objects.get().state == State.DOUBTFUL
    moving_clock.advance(3600)
    process_due()
    assert Delivery.objects.get().state == State.EXPIRED
    assert sent_names() == ["p1"]


def test_urgent_uses_the_short_verification_schedule(two_providers, moving_clock):
    SimulatedProvider.script("p1", "doubtful")
    send(envelope(urgent=True))
    moving_clock.advance(11)
    process_due()
    moving_clock.advance(21)
    process_due()
    assert Delivery.objects.get().state == State.SENT


def test_sync_budget_used_up_leaves_the_delivery_pending(two_providers):
    result = send(envelope(sync_budget=0))
    assert result.states == {"ana@example.com": State.PENDING}
    assert sent_names() == []
    assert process_due()["sent"] == 1


def test_async_send_only_records_and_the_sweep_sends(two_providers):
    result = send(envelope(), sync=False)
    assert result.states == {"ana@example.com": State.PENDING}
    assert sent_names() == []
    process_due()
    assert Delivery.objects.get().state == State.SENT


def test_a_delivery_is_never_sent_twice_by_two_processes(two_providers):
    send(envelope(), sync=False)
    delivery = Delivery.objects.get()
    mailer = NaradaMultiMailer()
    assert mailer.process(delivery.pk) == State.SENT
    assert mailer.process(delivery.pk) is None
    assert sent_names() == ["p1"]


def test_stale_sending_delivery_is_recovered_as_doubtful(two_providers, moving_clock):
    send(envelope(), sync=False)
    Delivery.objects.update(
        state=State.SENDING, claimed_at=moving_clock.now(), provider="p1"
    )
    moving_clock.advance(301)
    summary = process_due()
    assert summary["recovered"] == 1
    assert Delivery.objects.get().state == State.DOUBTFUL


# ---------------------------------------------------- hooks and recipients


def test_dedupe_key_creates_one_message(two_providers):
    first = send(envelope(dedupe_key="order-1"))
    second = send(envelope(dedupe_key="order-1"))
    assert not first.duplicate and second.duplicate
    assert second.message_id == first.message_id
    assert Message.objects.count() == 1
    assert sent_names() == ["p1"]


def test_pre_send_hook_can_block(settings):
    settings.NARADA = narada_settings(PRE_SEND=lambda env: Block("lockdown"))
    result = send(envelope())
    assert result.states == {"ana@example.com": State.BLOCKED}
    assert result.deliveries[0].reason == "lockdown"
    assert sent_names() == []
    assert DailyStat.objects.get().blocked == 1
    assert Message.objects.get().finished_at is not None


def test_pre_send_hook_can_rewrite_recipients(settings):
    settings.NARADA = narada_settings(
        PRE_SEND=lambda env: Rewrite(to=["sandbox@example.com"], cc=[])
    )
    result = send(envelope(to=["a@example.com", "b@example.com"], cc=["c@example.com"]))
    assert list(result.states) == ["sandbox@example.com"]
    outgoing = SimulatedProvider.sent[0][1]
    assert outgoing.to == "sandbox@example.com" and outgoing.cc == []


def test_one_delivery_per_recipient_and_copies_travel_once(two_providers):
    result = send(
        envelope(
            to=["a@example.com", "b@example.com"],
            cc=["c@example.com"],
            bcc=["d@example.com"],
        )
    )
    assert result.ok and len(result.deliveries) == 2
    first, second = [item[1] for item in SimulatedProvider.sent]
    assert (first.to, first.cc, first.bcc) == ("a@example.com", ["c@example.com"], ["d@example.com"])
    assert (second.to, second.cc, second.bcc) == ("b@example.com", [], [])
    ids = {d.correlation_id for d in result.deliveries}
    assert len(ids) == 2


def test_track_copies_gives_each_bcc_its_own_delivery(two_providers):
    result = send(envelope(bcc=["partner@example.com"], track_copies=True))
    assert [(d.recipient, d.kind) for d in result.deliveries] == [
        ("ana@example.com", "to"),
        ("partner@example.com", "bcc"),
    ]
    assert [item[1].bcc for item in SimulatedProvider.sent] == [[], []]


# ------------------------------------------------- notifications and state


@pytest.mark.django_db(transaction=True)
def test_state_changes_reach_the_signal_and_the_callback(settings):
    from narada.signals import delivery_state_changed

    seen = []
    called = []
    settings.NARADA = narada_settings(ON_STATE_CHANGE=lambda **kw: called.append(kw))

    def receiver(sender, **kwargs):
        seen.append((kwargs["previous_state"], kwargs["state"], kwargs["provider"]))

    delivery_state_changed.connect(receiver)
    try:
        SimulatedProvider.script("p1", "provider_error")
        result = send(envelope(reference="log-7"))
    finally:
        delivery_state_changed.disconnect(receiver)
    assert seen == [("sending", "sent", "p2")]
    assert called[0]["reference"] == "log-7"
    assert called[0]["correlation_id"] == result.deliveries[0].correlation_id


@pytest.mark.django_db(transaction=True)
def test_a_failing_receiver_does_not_break_the_send(two_providers):
    from narada.signals import delivery_state_changed

    def receiver(sender, **kwargs):
        raise RuntimeError("boom")

    delivery_state_changed.connect(receiver)
    try:
        assert send(envelope()).ok
    finally:
        delivery_state_changed.disconnect(receiver)


def test_lookups_by_correlation_id_and_by_change_time(two_providers, moving_clock):
    result = send(envelope())
    correlation_id = result.deliveries[0].correlation_id
    assert get_delivery(correlation_id).state == State.SENT
    before = moving_clock.now()
    moving_clock.advance(10)
    send(envelope(to=["later@example.com"]))
    recent = changed_since(before + (moving_clock.now() - before) / 2)
    assert [d.recipient for d in recent] == ["later@example.com"]


def test_heartbeat_is_stale_until_the_sweep_runs(two_providers, moving_clock):
    assert heartbeat.is_stale()
    process_due()
    assert not heartbeat.is_stale()
    moving_clock.advance(601)
    assert heartbeat.status()["stale"]


def test_check_command_exit_code(two_providers):
    from django.core.management import call_command

    with pytest.raises(SystemExit) as error:
        call_command("narada_check")
    assert error.value.code == 1
    call_command("narada_process")
    call_command("narada_check")


# ---------------------------------------------------------------- retention


def test_body_and_attachments_are_deleted_after_success(two_providers):
    attachment = Attachment("a.txt", b"hello", "text/plain")
    send(envelope(attachments=[attachment]), sync=False)
    message = Message.objects.get()
    path = message.attachments[0]["path"]
    assert default_storage.exists(path)
    process_due()
    outgoing = SimulatedProvider.sent[0][1]
    assert outgoing.attachments[0].content == b"hello"
    message.refresh_from_db()
    assert message.body is None and message.attachments == []
    assert message.finished_ok is True
    assert not default_storage.exists(path)


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("../../escape.txt", "0-escape.txt"),
        ("a\\b.txt", "0-b.txt"),
        ("..", "0-attachment"),
        ("/", "0-attachment"),
    ],
)
@pytest.mark.django_db
def test_attachment_filename_never_leaves_its_folder(two_providers, raw, expected):
    send(envelope(attachments=[Attachment(raw, b"hello", "text/plain")]), sync=False)
    message = Message.objects.get()
    item = message.attachments[0]
    folder = f"narada/{message.uid}/"
    assert item["path"].startswith(folder)
    assert item["path"].split(folder, 1)[1] == expected
    # The display name is kept for the Content-Disposition header.
    assert item["filename"] == raw


def test_everything_is_kept_after_an_error_until_its_retention_ends(
    two_providers, moving_clock
):
    SimulatedProvider.script("p1", "message_error")
    send(envelope(attachments=[Attachment("a.txt", b"hello", "text/plain")]))
    message = Message.objects.get()
    path = message.attachments[0]["path"]
    assert message.body == {"text": "Body", "html": ""}
    assert default_storage.exists(path)
    assert Attempt.objects.get().response_raw == "{}"
    moving_clock.advance(31 * 86400)
    process_due()
    message.refresh_from_db()
    assert message.body is None
    assert not default_storage.exists(path)
    assert Attempt.objects.get().response_raw is None
    assert Delivery.objects.get().error is None


def test_records_are_deleted_and_the_counters_survive(two_providers, moving_clock):
    send(envelope())
    moving_clock.advance(91 * 86400)
    process_due()
    assert Message.objects.count() == 0 and Delivery.objects.count() == 0
    assert DailyStat.objects.get(provider="p1").sent == 1


def test_retention_can_be_set_per_route(settings, moving_clock):
    from datetime import timedelta

    settings.NARADA = narada_settings(
        ROUTES={
            "keep": {
                "providers": ["p1"],
                "retention": {"BODY_ON_SUCCESS": timedelta(days=7)},
            }
        }
    )
    send(envelope(route="keep"))
    assert Message.objects.get().body is not None
    moving_clock.advance(8 * 86400)
    process_due()
    assert Message.objects.get().body is None


def test_purge_address_erases_a_recipient(two_providers):
    from narada.retention import purge_address

    SimulatedProvider.script("p1", "message_error")
    send(envelope(cc=["copy@example.com"]))
    assert purge_address("ANA@example.com") >= 1
    delivery = Delivery.objects.get()
    assert delivery.recipient == "" and delivery.error is None
    assert Message.objects.get().body is None
    purge_address("copy@example.com")
    assert Message.objects.get().cc == []


# ---------------------------------------------------------------- CAN_SEND

GATE = {"decision": None}


def gate(check):
    decision = GATE["decision"]
    if isinstance(decision, Exception):
        raise decision
    return decision


@pytest.fixture
def gated(settings):
    settings.NARADA = narada_settings(CAN_SEND=gate, DEFAULT_SYNC=False)
    GATE["decision"] = None
    yield GATE
    GATE["decision"] = None


def test_can_send_blocks_a_message_recorded_earlier(gated):
    send(envelope(reference="log-1"))
    gated["decision"] = Block("lockdown")
    process_due()
    row = Delivery.objects.get()
    assert (row.state, row.state_reason) == (State.BLOCKED, "lockdown")
    assert SimulatedProvider.sent == []


def test_can_send_pause_keeps_it_pending_until_released(gated, moving_clock):
    from narada import Pause

    send(envelope())
    gated["decision"] = Pause("migration")
    process_due()
    assert Delivery.objects.get().state == State.PENDING
    gated["decision"] = None
    process_due()
    assert SimulatedProvider.sent == []
    moving_clock.advance(61)
    process_due()
    assert Delivery.objects.get().state == State.SENT


def test_paused_delivery_still_expires(gated, moving_clock):
    from narada import Pause

    send(envelope(expires_after=120))
    gated["decision"] = Pause("migration")
    process_due()
    moving_clock.advance(121)
    process_due()
    assert Delivery.objects.get().state == State.EXPIRED


@pytest.mark.django_db(transaction=True)
def test_can_send_that_raises_holds_the_send_and_reports_it(settings, gated):
    seen = []
    settings.NARADA = {**settings.NARADA, "ON_ERROR": lambda event, **kw: seen.append(event)}
    gated["decision"] = RuntimeError("boom")
    send(envelope(), sync=True)
    assert Delivery.objects.get().state == State.PENDING
    assert SimulatedProvider.sent == [] and "can_send_failed" in seen


def test_no_stale_warning_before_the_sweep_had_time_to_run(two_providers, moving_clock, caplog):
    send(envelope(), sync=False)
    assert "process_due has not run" not in caplog.text
    moving_clock.advance(601)
    send(envelope(to=["b@example.com"]), sync=False)
    assert "process_due has not run" in caplog.text
