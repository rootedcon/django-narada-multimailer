import json

import pytest
import requests

from narada import Block, Mailing, Recipient, Rewrite, Variant, get_mailing, render, suppression
from narada.mailer import process_due, send_mailing
from narada.models import Attempt, DailyStat, Delivery, MailingChunk, Message, ProviderState
from narada.providers import base, batch_api
from narada.providers.base import BatchResult
from narada.providers.django_backend import DjangoBackendProvider
from narada.providers.simulated import SimulatedProvider

from .conftest import SIMULATED, narada_settings
from .test_verify import FakeHttp, FakeResponse

pytestmark = pytest.mark.django_db

State = Delivery.State


def batch_settings(size=3, **extra):
    """p1 and p2 with native batch, p1 first."""
    providers = {
        "p1": {"class": SIMULATED, "batch_size": size},
        "p2": {"class": SIMULATED, "batch_size": size},
    }
    return narada_settings(PROVIDERS=providers, **extra)


def variants():
    return {
        "es": Variant(
            subject="Hola {{name}}",
            text="Hola {{name}}, baja: {{unsub}}",
            html="<p>Hola {{ name }}</p><a href=\"{{unsub}}\">baja</a>",
            headers={"List-Unsubscribe": "<{{unsub}}>"},
        ),
        "en": Variant(subject="Hi {{name}}", text="Hi {{name}}"),
    }


def person(index, variant="es", **kwargs):
    values = {
        "email": f"p{index}@example.com",
        "variant": variant,
        "variables": {"name": f"N{index}", "unsub": f"https://x.test/u/{index}?a=1&b=2"},
        "reference": f"log-{index}",
    }
    values.update(kwargs)
    return Recipient(**values)


def mailing(recipients, **kwargs):
    return Mailing(variants=variants(), recipients=recipients, **kwargs)


def states():
    return dict(Delivery.objects.values_list("recipient", "state"))


# ------------------------------------------------------------------- render


def test_render_escapes_html_values_only():
    values = {"name": "<b>Ana & Co</b>"}
    assert render.render("Hi {{ name }}", values) == "Hi <b>Ana & Co</b>"
    assert render.render("Hi {{name}}", values, html=True) == "Hi &lt;b&gt;Ana &amp; Co&lt;/b&gt;"
    assert render.placeholders("{{a}} {{ b }}", "{% if x %}{{a}}") == {"a", "b"}
    with pytest.raises(ValueError):
        render.render_header("{{a}}", {"a": "x\r\nBcc: evil@example.com"})


# ------------------------------------------------------------------- record


def test_recording_a_mailing_sends_nothing_and_stores_each_variant_once(settings):
    settings.NARADA = batch_settings()
    result = send_mailing(mailing([person(1), person(2), person(3, "en")]))
    assert result.total == 3
    assert result.counts == {"pending": 3}
    assert not result.finished
    assert SimulatedProvider.batches == [] and SimulatedProvider.sent == []
    assert Message.objects.count() == 2
    assert Message.objects.get(variant="es").body["text"] == "Hola {{name}}, baja: {{unsub}}"
    row = Delivery.objects.get(recipient="p1@example.com")
    assert row.variables["name"] == "N1" and row.reference == "log-1" and row.batchable


def test_missing_variable_fails_that_recipient_and_the_rest_goes(settings):
    settings.NARADA = batch_settings()
    broken = person(2, variables={"name": "N2"})
    result = send_mailing(mailing([person(1), broken]))
    assert result.counts == {"pending": 1, "failed": 1}
    problem = result.problems[0]
    assert problem.recipient == "p2@example.com" and problem.reference == "log-2"
    assert problem.reason == "missing variables: unsub"
    process_due()
    assert states() == {"p1@example.com": "sent", "p2@example.com": "failed"}


def test_line_break_in_a_header_variable_fails_that_recipient(settings):
    settings.NARADA = batch_settings()
    evil = person(1, variables={"name": "N", "unsub": "x\nBcc: a@b.c"})
    result = send_mailing(mailing([evil]))
    assert result.counts == {"failed": 1}
    assert "line break" in result.problems[0].reason


def test_undeclared_variant_rejects_the_mailing(settings):
    settings.NARADA = batch_settings()
    with pytest.raises(ValueError):
        send_mailing(mailing([person(1, "fr")]))
    assert Message.objects.count() == 0


def test_suppressed_and_duplicate_recipients(settings):
    settings.NARADA = batch_settings()
    suppression.suppress("p2@example.com")
    first = send_mailing(mailing([person(1, dedupe_key="k1"), person(2)]))
    assert first.counts == {"pending": 1, "suppressed": 1}
    again = send_mailing(mailing([person(1, dedupe_key="k1"), person(1, dedupe_key="k1")]))
    assert again.duplicates == 2 and again.total == 0


def test_mailing_dedupe_key_returns_the_existing_mailing(settings):
    settings.NARADA = batch_settings()
    first = send_mailing(mailing([person(1)], dedupe_key="comm-7"))
    again = send_mailing(mailing([person(1), person(2)], dedupe_key="comm-7"))
    assert again.duplicate and again.mailing_id == first.mailing_id
    assert Delivery.objects.count() == 1


def blocker(envelope):
    if envelope.to == ["p1@example.com"]:
        return Block("lockdown")
    return Rewrite(to=["sandbox@example.com"])


def test_pre_send_hook_applies_to_each_recipient(settings):
    settings.NARADA = batch_settings(PRE_SEND=blocker)
    result = send_mailing(mailing([person(1), person(2)]))
    assert result.counts == {"blocked": 1, "pending": 1}
    assert states() == {"p1@example.com": "blocked", "sandbox@example.com": "pending"}


# -------------------------------------------------------------------- chunks


def test_chunks_follow_the_provider_limit_and_stay_on_one_provider(settings):
    settings.NARADA = batch_settings(size=3)
    result = send_mailing(mailing([person(i) for i in range(7)] + [person(9, "en")]))
    summary = process_due()
    # 7 "es" recipients in chunks of 3, plus one chunk for "en".
    assert summary["chunks"] == 4
    assert [len(outgoings) for _, outgoings, _ in SimulatedProvider.batches] == [3, 3, 1, 1]
    assert {name for name, _, _ in SimulatedProvider.batches} == {"p1"}
    assert SimulatedProvider.sent == []
    status = get_mailing(result.mailing_id)
    assert status.counts == {"sent": 8} and status.finished
    assert MailingChunk.objects.filter(state="done").count() == 4
    assert DailyStat.objects.get(provider="p1").sent == 8
    assert Attempt.objects.count() == 8


def test_each_recipient_gets_its_own_rendered_message(settings):
    settings.NARADA = batch_settings()
    send_mailing(mailing([person(1, variables={"name": "A&B", "unsub": "https://x.test/?a=1&b=2"})]))
    process_due()
    outgoing = SimulatedProvider.batches[0][1][0]
    assert outgoing.subject == "Hola A&B"
    assert outgoing.text == "Hola A&B, baja: https://x.test/?a=1&b=2"
    assert outgoing.html == '<p>Hola A&amp;B</p><a href="https://x.test/?a=1&amp;b=2">baja</a>'
    assert outgoing.headers["List-Unsubscribe"] == "<https://x.test/?a=1&b=2>"
    row = Delivery.objects.get()
    assert outgoing.correlation_id == str(row.correlation_id)
    # Values are body: gone once the delivery is sent.
    assert row.variables is None and row.provider_message_id
    assert Message.objects.get(variant="es").body is None


@pytest.mark.django_db(transaction=True)
def test_every_result_carries_the_recipient_reference(settings):
    seen = []
    settings.NARADA = batch_settings(ON_STATE_CHANGE=lambda **kw: seen.append(kw))
    send_mailing(mailing([person(1), person(2, variables={})]))
    process_due()
    assert {(e["reference"], e["state"]) for e in seen} == {("log-1", "sent"), ("log-2", "failed")}


def test_chunk_budget_per_run(settings):
    settings.NARADA = batch_settings(size=2, MAILING_CHUNKS_PER_RUN=2)
    send_mailing(mailing([person(i) for i in range(6)]))
    assert process_due()["chunks"] == 2
    assert Delivery.objects.filter(state="sent").count() == 4
    assert process_due()["chunks"] == 1
    assert Delivery.objects.filter(state="sent").count() == 6


def test_per_message_results_inside_a_chunk(settings):
    settings.NARADA = batch_settings(size=4)
    SimulatedProvider.script_batch(
        "p1", [base.ACCEPTED, base.MESSAGE_ERROR, base.RECIPIENT_REJECTED, base.PROVIDER_ERROR]
    )
    send_mailing(mailing([person(i) for i in range(4)]))
    process_due()
    assert states() == {
        "p0@example.com": "sent",
        "p1@example.com": "failed",
        "p2@example.com": "suppressed",
        # Only the message the provider did not take fails over, one by one.
        "p3@example.com": "sent",
    }
    assert suppression.is_suppressed("p2@example.com")
    assert Delivery.objects.get(recipient="p3@example.com").provider == "p2"
    assert [name for name, _, _ in SimulatedProvider.sent] == ["p2"]


def test_refused_request_goes_one_by_one(settings):
    settings.NARADA = batch_settings()
    SimulatedProvider.script_batch("p1", base.MESSAGE_ERROR)
    SimulatedProvider.script("p1", base.ACCEPTED, base.MESSAGE_ERROR)
    send_mailing(mailing([person(1), person(2)]))
    process_due()
    assert states() == {"p1@example.com": "sent", "p2@example.com": "failed"}
    assert MailingChunk.objects.get().state == "released"


def test_failed_chunks_cut_the_provider_and_the_next_one_takes_over(settings):
    settings.NARADA = batch_settings(size=2, BREAKER={"FAILURES": 2})
    SimulatedProvider.script_batch("p1", base.PROVIDER_ERROR, base.PROVIDER_ERROR)
    send_mailing(mailing([person(i) for i in range(4)]))
    process_due()
    process_due()
    assert ProviderState.objects.get(name="p1").open_until is not None
    assert Delivery.objects.filter(state="pending").count() == 4
    process_due()
    assert Delivery.objects.filter(state="sent", provider="p2").count() == 4
    assert [name for name, _, _ in SimulatedProvider.batches] == ["p1", "p1", "p2", "p2"]


def test_rate_limit_waits_without_cutting_the_provider(settings, moving_clock):
    settings.NARADA = batch_settings(BREAKER={"FAILURES": 1})
    limited = BatchResult(base.PROVIDER_ERROR, status_code=429, retry_after=20)
    SimulatedProvider.script_batch("p1", limited)
    send_mailing(mailing([person(1)]))
    process_due()
    assert not ProviderState.objects.filter(open_until__isnull=False).exists()
    process_due()
    assert len(SimulatedProvider.batches) == 1
    moving_clock.advance(21)
    process_due()
    assert states() == {"p1@example.com": "sent"}
    assert Delivery.objects.get().provider == "p1"


def test_provider_without_batch_sends_one_by_one(two_providers):
    send_mailing(mailing([person(1), person(2)]))
    process_due()
    assert SimulatedProvider.batches == []
    assert [o.subject for _, o, _ in SimulatedProvider.sent] == ["Hola N1", "Hola N2"]
    assert Delivery.objects.filter(state="sent", provider="p1").count() == 2


def test_address_suppressed_after_recording_is_left_out_of_the_chunk(settings):
    settings.NARADA = batch_settings()
    send_mailing(mailing([person(1), person(2)]))
    suppression.suppress("p1@example.com")
    process_due()
    assert states() == {"p1@example.com": "suppressed", "p2@example.com": "sent"}
    assert len(SimulatedProvider.batches[0][1]) == 1


def test_mailing_expires(settings, moving_clock):
    settings.NARADA = batch_settings()
    send_mailing(mailing([person(1)], expires_after=60))
    moving_clock.advance(61)
    process_due()
    assert states() == {"p1@example.com": "expired"}
    assert SimulatedProvider.batches == []


# ------------------------------------------------------------------ doubtful


def replay_settings(**extra):
    providers = {
        "p1": {"class": SIMULATED, "batch_size": 5, "batch_replay_safe": True},
        "p2": {"class": SIMULATED},
    }
    return narada_settings(PROVIDERS=providers, **extra)


def test_doubtful_chunk_is_replayed_whole_with_the_same_key(settings, moving_clock):
    settings.NARADA = replay_settings()
    SimulatedProvider.script_batch("p1", base.DOUBTFUL)
    send_mailing(mailing([person(1), person(2)]))
    process_due()
    assert set(states().values()) == {"doubtful"}
    process_due()
    assert len(SimulatedProvider.batches) == 1
    moving_clock.advance(31)
    process_due()
    assert set(states().values()) == {"sent"}
    (_, first, key1), (_, second, key2) = SimulatedProvider.batches
    assert key1 == key2 == str(MailingChunk.objects.get().uid)
    assert [(o.to, o.subject, o.html) for o in first] == [(o.to, o.subject, o.html) for o in second]
    assert SimulatedProvider.sent == []


def test_unconfirmed_chunk_ends_up_sent_one_by_one_elsewhere(settings, moving_clock):
    settings.NARADA = replay_settings(VERIFY_DELAYS=[30, 60])
    SimulatedProvider.script_batch("p1", base.DOUBTFUL, base.DOUBTFUL, base.DOUBTFUL)
    send_mailing(mailing([person(1)]))
    process_due()
    moving_clock.advance(31)
    process_due()
    assert states() == {"p1@example.com": "doubtful"}
    moving_clock.advance(31)
    process_due()
    assert states() == {"p1@example.com": "sent"}
    assert Delivery.objects.get().provider == "p2"


def test_doubtful_chunk_without_safe_replay_is_verified_per_delivery(settings, moving_clock):
    settings.NARADA = batch_settings()
    SimulatedProvider.script_batch("p1", base.DOUBTFUL)
    SimulatedProvider.script_verify("p1", True, False)
    send_mailing(mailing([person(1), person(2)]))
    process_due()
    assert set(states().values()) == {"doubtful"}
    moving_clock.advance(31)
    process_due()
    assert Delivery.objects.get(recipient="p1@example.com").state == "sent"
    assert len(SimulatedProvider.batches) == 1


def test_chunk_left_by_a_crashed_process_is_recovered(settings, moving_clock):
    settings.NARADA = replay_settings()
    send_mailing(mailing([person(1)]))
    row = Delivery.objects.get()
    chunk = MailingChunk.objects.create(
        mailing=row.message.mailing, message=row.message, provider="p1",
        claimed_at=moving_clock.now(), created_at=moving_clock.now(),
        updated_at=moving_clock.now(),
    )
    Delivery.objects.update(state="sending", chunk=chunk, in_chunk=True, provider="p1")
    moving_clock.advance(301)
    process_due()
    assert states() == {"p1@example.com": "doubtful"}
    moving_clock.advance(31)
    process_due()
    assert states() == {"p1@example.com": "sent"}
    assert SimulatedProvider.batches[0][2] == str(chunk.uid)


# -------------------------------------------------------------- provider API


def outgoing(index=1, **kwargs):
    values = dict(
        correlation_id=f"id-{index}",
        sender="News <news@example.com>",
        to=f"p{index}@example.com",
        subject=f"Hola {index}",
        text="t",
        html="<p>h</p>",
        reply_to=["r@example.com"],
        headers={"List-Unsubscribe": f"<https://x.test/{index}>"},
        tags=["comm-7", "extra"],
        metadata={"k": "v"},
        options={"esp_extra": {"MessageStream": "broadcast"}},
    )
    values.update(kwargs)
    return base.Outgoing(**values)


def api_provider(esp, **connection):
    return DjangoBackendProvider("x", {"backend": esp, "connection": connection})


def test_postmark_batch_request_and_per_message_results(monkeypatch):
    provider = api_provider("postmark", server_token="test-token")
    assert provider.batch_limit == 500
    http = FakeHttp(
        FakeResponse(
            200,
            [
                {"ErrorCode": 0, "MessageID": "m-1", "To": "p1@example.com"},
                {"ErrorCode": 406, "Message": "inactive"},
                {"ErrorCode": 300, "Message": "bad address"},
            ],
        )
    )
    monkeypatch.setattr(batch_api, "http", http)
    result = provider.send_batch([outgoing(1), outgoing(2), outgoing(3)], "key", 30)
    method, url, kwargs = http.calls[0]
    assert (method, url) == ("POST", "https://api.postmarkapp.com/email/batch")
    assert kwargs["headers"]["X-Postmark-Server-Token"] == "test-token"
    first = json.loads(kwargs["data"])[0]
    assert first["To"] == "p1@example.com" and first["MessageStream"] == "broadcast"
    assert first["Metadata"] == {"k": "v", "narada_id": "id-1"}
    assert first["Tag"] == "comm-7" and first["ReplyTo"] == "r@example.com"
    assert {"Name": "List-Unsubscribe", "Value": "<https://x.test/1>"} in first["Headers"]
    assert result.result == base.ACCEPTED
    assert [i.result for i in result.items] == [
        base.ACCEPTED, base.RECIPIENT_REJECTED, base.MESSAGE_ERROR,
    ]
    assert result.items[0].message_id == "m-1"


def test_resend_batch_request_is_idempotent_and_repeatable(monkeypatch):
    provider = api_provider("resend", api_key="test-key")
    assert provider.batch_limit == 100 and provider.batch_replay_safe
    answer = {"data": [{"id": "r-1"}, {"id": "r-2"}]}
    http = FakeHttp(FakeResponse(200, answer), FakeResponse(200, answer))
    monkeypatch.setattr(batch_api, "http", http)
    messages = [outgoing(1, options={}), outgoing(2, options={})]
    result = provider.send_batch(messages, "chunk-key", 30)
    provider.send_batch(messages, "chunk-key", 30)
    (method, url, first), (_, _, second) = http.calls
    assert (method, url) == ("POST", "https://api.resend.com/emails/batch")
    assert first["headers"]["Idempotency-Key"] == "chunk-key"
    assert first["data"] == second["data"]
    sent = json.loads(first["data"])[0]
    assert sent["to"] == ["p1@example.com"]
    assert json.loads(sent["headers"]["X-Metadata"]) == {"k": "v", "narada_id": "id-1"}
    assert json.loads(sent["headers"]["X-Tags"]) == ["comm-7", "extra"]
    assert [i.message_id for i in result.items] == ["r-1", "r-2"]


def test_batch_http_errors_are_classified(monkeypatch):
    provider = api_provider("resend", api_key="test-key")
    limited = FakeResponse(429, {"message": "slow down"})
    limited.headers = {"Retry-After": "3"}
    responses = [limited, FakeResponse(403, {}), FakeResponse(422, {}), FakeResponse(409, {})]
    for response in responses[1:]:
        response.headers = {}
    monkeypatch.setattr(batch_api, "http", FakeHttp(*responses))
    got = [provider.send_batch([outgoing(1, options={})], "k", 30) for _ in range(4)]
    assert [r.result for r in got] == [
        base.PROVIDER_ERROR, base.ACCOUNT_ERROR, base.MESSAGE_ERROR, base.DOUBTFUL,
    ]
    assert got[0].retry_after == 3


def test_batch_timeout_is_doubtful_and_refused_connection_is_not(monkeypatch):
    provider = api_provider("postmark", server_token="test-token")

    def timeout(*args, **kwargs):
        raise requests.ReadTimeout("slow")

    def refused(*args, **kwargs):
        raise requests.ConnectTimeout("no route")

    monkeypatch.setattr(batch_api, "http", timeout)
    assert provider.send_batch([outgoing(1)], "k", 30).result == base.DOUBTFUL
    monkeypatch.setattr(batch_api, "http", refused)
    assert provider.send_batch([outgoing(1)], "k", 30).result == base.PROVIDER_ERROR


def test_resend_batch_takes_no_attachments():
    from narada import Attachment

    provider = api_provider("resend", api_key="test-key")
    with_file = outgoing(1, attachments=[Attachment("a.txt", b"x", "text/plain")])
    assert provider.batch_supports(with_file)
    assert api_provider("postmark", server_token="t").batch_supports(with_file) is None


# ------------------------------------------------------------------ CAN_SEND

GATE = {"decision": None, "seen": []}


def gate(check):
    GATE["seen"].append(check)
    decision = GATE["decision"]
    if isinstance(decision, Exception):
        raise decision
    return decision


@pytest.fixture
def gated():
    from narada import Pause

    GATE["decision"], GATE["seen"] = None, []
    yield GATE
    GATE["decision"] = None


def test_can_send_pauses_then_releases_a_mailing(settings, moving_clock, gated):
    from narada import Pause

    settings.NARADA = batch_settings(CAN_SEND=gate)
    send_mailing(mailing([person(1), person(2)], reference="comm-7"))
    gated["decision"] = Pause("migration", retry_after=120)
    process_due()
    assert set(states().values()) == {"pending"} and SimulatedProvider.batches == []
    check = gated["seen"][0]
    assert check.mailing_reference == "comm-7" and check.variant == "es" and check.recipient == ""
    gated["decision"] = None
    process_due()
    assert SimulatedProvider.batches == []
    moving_clock.advance(121)
    process_due()
    assert set(states().values()) == {"sent"}


def test_can_send_blocks_a_mailing_already_recorded(settings, gated):
    settings.NARADA = batch_settings(CAN_SEND=gate)
    result = send_mailing(mailing([person(1), person(2)]))
    gated["decision"] = Block("lockdown")
    process_due()
    assert set(states().values()) == {"blocked"}
    assert Delivery.objects.first().state_reason == "lockdown"
    assert SimulatedProvider.batches == [] and get_mailing(result.mailing_id).finished
