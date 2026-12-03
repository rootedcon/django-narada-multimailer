import smtplib

import pytest
import requests
from anymail.exceptions import (
    AnymailRecipientsRefused,
    AnymailRequestsAPIError,
    AnymailUnsupportedFeature,
)
from django.core import mail

from narada.envelope import Attachment
from narada.providers import base
from narada.providers.base import Outgoing
from narada.providers.django_backend import DjangoBackendProvider


class FakeResponse:
    def __init__(self, status_code, text=""):
        self.status_code = status_code
        self.text = text
        self.reason = "reason"

    def json(self):
        import json

        return json.loads(self.text)


def api_error(status_code, text=""):
    return AnymailRequestsAPIError("api", response=FakeResponse(status_code, text))


def network_error(kind):
    # Mirrors how anymail wraps a requests exception: both types at once.
    wrapped = type("Wrapped", (AnymailRequestsAPIError, kind), {})
    return wrapped("network")


def outgoing(**kwargs):
    values = {
        "correlation_id": "abc",
        "sender": "sender@example.com",
        "to": "ana@example.com",
        "subject": "Hi",
        "text": "Body",
    }
    values.update(kwargs)
    return Outgoing(**values)


@pytest.mark.parametrize(
    "exc, expected",
    [
        (api_error(500), base.PROVIDER_ERROR),
        (api_error(503), base.PROVIDER_ERROR),
        (api_error(429), base.PROVIDER_ERROR),
        (api_error(401), base.ACCOUNT_ERROR),
        (api_error(403), base.ACCOUNT_ERROR),
        (api_error(400), base.MESSAGE_ERROR),
        (api_error(422), base.MESSAGE_ERROR),
        (network_error(requests.ConnectTimeout), base.PROVIDER_ERROR),
        (network_error(requests.ReadTimeout), base.DOUBTFUL),
        (network_error(requests.ConnectionError), base.DOUBTFUL),
        (AnymailRecipientsRefused("refused"), base.RECIPIENT_REJECTED),
        (AnymailUnsupportedFeature("no"), base.UNSUPPORTED),
        (smtplib.SMTPAuthenticationError(535, b"bad"), base.ACCOUNT_ERROR),
        (smtplib.SMTPRecipientsRefused({}), base.RECIPIENT_REJECTED),
        (smtplib.SMTPDataError(451, b"later"), base.PROVIDER_ERROR),
        (smtplib.SMTPDataError(554, b"rejected"), base.MESSAGE_ERROR),
        (ConnectionRefusedError(), base.PROVIDER_ERROR),
        (TimeoutError(), base.DOUBTFUL),
    ],
)
def test_exception_classification(exc, expected):
    provider = DjangoBackendProvider("x", {"backend": "resend"})
    assert provider.classify_exception(exc).result == expected


def test_postmark_account_codes_are_account_errors():
    provider = DjangoBackendProvider("pm", {"backend": "postmark"})
    stream = api_error(422, '{"ErrorCode": 1235, "Message": "no such stream"}')
    content = api_error(422, '{"ErrorCode": 300, "Message": "invalid"}')
    assert provider.classify_exception(stream).result == base.ACCOUNT_ERROR
    assert provider.classify_exception(content).result == base.MESSAGE_ERROR
    assert provider.classify_exception(stream).raw.startswith('{"ErrorCode"')


def test_known_backends_get_their_size_limit():
    assert DjangoBackendProvider("pm", {"backend": "postmark"}).max_size == 10 * 1024**2
    assert DjangoBackendProvider("d", {"backend": "locmem"}).max_size is None
    assert DjangoBackendProvider("pm", {"backend": "postmark", "max_size": 5}).max_size == 5


def test_sends_html_attachments_and_inline_images_through_django():
    provider = DjangoBackendProvider("d", {"backend": "locmem"})
    result = provider.send(
        outgoing(
            html="<p>Hi <img src='cid:logo'></p>",
            cc=["c@example.com"],
            reply_to=["r@example.com"],
            attachments=[
                Attachment("doc.txt", b"text", "text/plain"),
                Attachment("logo.png", b"\x89PNG", "image/png", content_id="logo"),
            ],
        ),
        timeout=5,
    )
    assert result.result == base.ACCEPTED
    sent = mail.outbox[0]
    assert sent.cc == ["c@example.com"] and sent.reply_to == ["r@example.com"]
    raw = sent.message().as_string()
    assert "Content-ID: <logo>" in raw
    assert "doc.txt" in raw and "text/html" in raw


def test_anymail_backend_carries_our_id_as_metadata_and_one_tag_for_postmark():
    provider = DjangoBackendProvider("pm", {"backend": "postmark"})
    message = provider.build_message(
        outgoing(tags=["a", "b"], metadata={"k": "v"}), connection=None
    )
    assert message.metadata == {"k": "v", "narada_id": "abc"}
    assert message.tags == ["a"]


def test_credentials_callable_feeds_the_connection(settings):
    settings.NARADA = {"CREDENTIALS": lambda name, config: {"api_key": f"key-{name}"}}
    provider = DjangoBackendProvider("rs", {"backend": "resend"})
    kwargs = provider.connection_kwargs(outgoing(), timeout=7)
    assert kwargs == {"api_key": "key-rs", "timeout": 7}
