import json

import pytest

from narada import Envelope
from narada.mailer import process_due, send
from narada.models import Delivery
from narada.providers import base, verify
from narada.providers.django_backend import DjangoBackendProvider

pytestmark = pytest.mark.django_db

State = Delivery.State


class FakeResponse:
    def __init__(self, status_code=200, payload=None):
        self.status_code = status_code
        self._payload = payload if payload is not None else {}
        self.text = json.dumps(self._payload)
        self.reason = "reason"

    def json(self):
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


class FakeHttp:
    """Records calls and answers from a queue."""

    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls = []

    def __call__(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        return self.responses.pop(0)


def make_delivery(recipient="ana@example.com"):
    send(Envelope(to=[recipient], subject="s", text="t"), sync=False)
    return Delivery.objects.get()


# ----------------------------------------------------------------- Postmark


def postmark_provider():
    return DjangoBackendProvider(
        "pm", {"backend": "postmark", "connection": {"server_token": "token-1"}}
    )


def test_postmark_searches_our_metadata_in_the_right_stream(monkeypatch):
    http = FakeHttp(FakeResponse(payload={"TotalCount": 1, "Messages": [{"MessageID": "pm-9"}]}))
    monkeypatch.setattr(verify, "http", http)
    delivery = make_delivery()
    options = {"esp_extra": {"MessageStream": "broadcast"}}
    result = postmark_provider().verify(delivery, options=options, timeout=5)
    assert (result.found, result.message_id) == (True, "pm-9")
    method, url, kwargs = http.calls[0]
    assert (method, url) == ("GET", "https://api.postmarkapp.com/messages/outbound")
    assert kwargs["params"]["metadata_narada_id"] == str(delivery.correlation_id)
    assert kwargs["params"]["messagestream"] == "broadcast"
    assert kwargs["headers"]["X-Postmark-Server-Token"] == "token-1"
    assert kwargs["timeout"] == 5


def test_postmark_not_found_and_api_error(monkeypatch):
    delivery = make_delivery()
    monkeypatch.setattr(verify, "http", FakeHttp(FakeResponse(payload={"Messages": []})))
    assert postmark_provider().verify(delivery).found is False
    http = FakeHttp(FakeResponse(status_code=500))
    monkeypatch.setattr(verify, "http", http)
    assert postmark_provider().verify(delivery).found is None
    # Without a stream option the search uses Postmark's default one.
    assert http.calls[0][2]["params"]["messagestream"] == "outbound"


def test_missing_credentials_mean_unknown_not_a_crash(monkeypatch):
    monkeypatch.setattr(verify, "http", FakeHttp())
    provider = DjangoBackendProvider("pm", {"backend": "postmark"})
    assert provider.verify(make_delivery()).found is None


# ----------------------------------------------------------------- SendGrid


def sendgrid_provider():
    return DjangoBackendProvider(
        "sg", {"backend": "sendgrid", "connection": {"api_key": "sg-key"}}
    )


def test_sendgrid_matches_our_id_in_custom_args(monkeypatch):
    delivery = make_delivery()
    http = FakeHttp(
        FakeResponse(payload={"messages": [{"sg_message_id": "A.1"}, {"sg_message_id": "B.1"}]}),
        FakeResponse(payload={"custom_args": {"narada_id": "someone-else"}}),
        FakeResponse(payload={"custom_args": {"narada_id": str(delivery.correlation_id)}}),
    )
    monkeypatch.setattr(verify, "http", http)
    result = sendgrid_provider().verify(delivery, timeout=5)
    assert (result.found, result.message_id) == (True, "B.1")
    method, url, kwargs = http.calls[0]
    assert (method, url) == ("POST", "https://api.sendgrid.com/v3/logs")
    assert kwargs["json"]["query"].startswith("to_email = 'ana@example.com' AND ")
    assert 'sg_message_id_created_at >= TIMESTAMP "' in kwargs["json"]["query"]
    assert kwargs["headers"]["Authorization"] == "Bearer sg-key"
    assert http.calls[2][1] == "https://api.sendgrid.com/v3/logs/B.1"


def test_sendgrid_not_found_unknown_and_unsafe_recipient(monkeypatch):
    delivery = make_delivery()
    monkeypatch.setattr(verify, "http", FakeHttp(FakeResponse(payload={"messages": []})))
    assert sendgrid_provider().verify(delivery).found is False
    monkeypatch.setattr(verify, "http", FakeHttp(FakeResponse(status_code=429)))
    assert sendgrid_provider().verify(delivery).found is None
    # One entry could not be read, so "not found" cannot be trusted.
    monkeypatch.setattr(
        verify,
        "http",
        FakeHttp(
            FakeResponse(payload={"messages": [{"sg_message_id": "A.1"}]}),
            FakeResponse(status_code=404),
        ),
    )
    assert sendgrid_provider().verify(delivery).found is None
    Delivery.objects.update(recipient="o'hara@example.com")
    quoted = Delivery.objects.get()
    http = FakeHttp()
    monkeypatch.setattr(verify, "http", http)
    assert sendgrid_provider().verify(quoted).found is None
    assert http.calls == []


# ------------------------------------------------------------------- Resend


def resend_provider():
    return DjangoBackendProvider(
        "rs", {"backend": "resend", "connection": {"api_key": "re-key"}}
    )


def resend_outgoing(**kwargs):
    values = {
        "correlation_id": "id-1",
        "sender": "sender@example.com",
        "to": "ana@example.com",
        "subject": "Hi",
        "text": "Body",
        "html": "<p>Body</p>",
        "tags": ["welcome"],
        "metadata": {"k": "v"},
        "idempotency_key": "id-1",
    }
    values.update(kwargs)
    return base.Outgoing(**values)


def resend_request(provider, outgoing):
    """Build the HTTP request anymail would send, without sending it."""
    from django.core.mail import get_connection

    connection = get_connection(
        provider.backend_path, **provider.connection_kwargs(outgoing, 5)
    )
    message = provider.build_message(outgoing, connection)
    payload = connection.build_message_payload(message, {})
    return payload.get_request_params(connection.api_url)


def test_resend_request_carries_the_idempotency_key_and_is_repeatable():
    provider = resend_provider()
    first = resend_request(provider, resend_outgoing())
    second = resend_request(provider, resend_outgoing())
    assert first["headers"]["Idempotency-Key"] == "id-1"
    # A replay is only recognised if the body is byte for byte the same.
    assert first["data"] == second["data"]
    assert json.loads(first["data"])["to"] == ["ana@example.com"]


def test_resend_verifies_by_replaying_the_same_request(monkeypatch):
    provider = resend_provider()
    answers = [
        base.AttemptResult(base.ACCEPTED, message_id="re-1"),
        base.AttemptResult(base.MESSAGE_ERROR, error_detail="422"),
        base.AttemptResult(base.DOUBTFUL, error_detail="409 in progress"),
    ]
    sent = []

    def fake_send(outgoing, timeout):
        sent.append(outgoing.idempotency_key)
        return answers.pop(0)

    monkeypatch.setattr(provider, "send", fake_send)
    delivery = make_delivery()
    build = lambda: resend_outgoing()
    found = provider.verify(delivery, build_outgoing=build)
    assert (found.found, found.message_id, found.attempt.result) == (True, "re-1", "accepted")
    assert provider.verify(delivery, build_outgoing=build).found is False
    assert provider.verify(delivery, build_outgoing=build).found is None
    assert sent == ["id-1"] * 3


def test_resend_conflict_on_the_key_is_doubtful_not_a_content_error():
    from .test_django_backend import api_error

    provider = resend_provider()
    assert provider.classify_exception(api_error(409)).result == base.DOUBTFUL


# ------------------------------------------------- the sweep uses the answer


def test_sweep_records_the_replay_and_marks_the_delivery_sent(
    settings, moving_clock, monkeypatch
):
    from narada.providers.simulated import SimulatedProvider

    class ReplayingProvider(SimulatedProvider):
        def verify(self, delivery, options=None, build_outgoing=None, timeout=None):
            outgoing = build_outgoing()
            assert outgoing.idempotency_key == str(delivery.correlation_id)
            attempt = base.AttemptResult(base.ACCEPTED, message_id="replayed-1")
            return base.VerifyResult(True, message_id="replayed-1", attempt=attempt)

    settings.NARADA = {"PROVIDERS": {"p1": {"class": ReplayingProvider}}}
    SimulatedProvider.script("p1", "doubtful")
    send(Envelope(to=["ana@example.com"], subject="s", text="t"))
    moving_clock.advance(31)
    assert process_due()["sent"] == 1
    delivery = Delivery.objects.get()
    assert delivery.state == State.SENT
    assert delivery.provider_message_id == "replayed-1"
    assert [a.result for a in delivery.attempts.all()] == ["doubtful", "accepted"]
    assert delivery.attempts_count == 2
