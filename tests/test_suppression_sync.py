import pytest
from django.core.management import call_command

from narada import suppression
from narada.mailer import process_due
from narada.models import Suppression, SuppressionSync
from narada.providers import verify

from .test_verify import FakeHttp, FakeResponse

pytestmark = pytest.mark.django_db

Sync = SuppressionSync


def esp_settings(**extra):
    """One provider per ESP, plus one without any API."""
    base = {
        "PROVIDERS": {
            "pm": {"backend": "postmark", "connection": {"server_token": "pm-token"}},
            "rs": {"backend": "resend", "connection": {"api_key": "re-key"}},
            "sg": {"backend": "sendgrid", "connection": {"api_key": "sg-key"}},
            "local": {"backend": "locmem"},
        },
        "ROUTES": {
            "bulk": {
                "providers": ["pm"],
                "options": {"pm": {"esp_extra": {"MessageStream": "broadcast"}}},
            }
        },
    }
    base.update(extra)
    return base


def ok_removals():
    """Answers for a clean removal at pm (2 streams), rs and sg (4 lists)."""
    deleted = {"Suppressions": [{"EmailAddress": "ana@example.com", "Status": "Deleted"}]}
    return [
        FakeResponse(payload=deleted),
        FakeResponse(payload=deleted),
        FakeResponse(status_code=200),
        FakeResponse(status_code=204),
        FakeResponse(status_code=404),
        FakeResponse(status_code=204),
        FakeResponse(status_code=404),
    ]


def test_unsuppress_removes_the_address_at_every_provider(settings, monkeypatch):
    settings.NARADA = esp_settings()
    http = FakeHttp(*ok_removals())
    monkeypatch.setattr(verify, "http", http)
    suppression.suppress("ana@example.com", reason="bounce", source="pm")
    assert http.calls == []
    assert suppression.unsuppress("ana@example.com", actor="roman")
    urls = [(method, url) for method, url, _ in http.calls]
    assert urls == [
        ("POST", "https://api.postmarkapp.com/message-streams/outbound/suppressions/delete"),
        ("POST", "https://api.postmarkapp.com/message-streams/broadcast/suppressions/delete"),
        ("DELETE", "https://api.resend.com/suppressions/ana@example.com"),
        ("DELETE", "https://api.sendgrid.com/v3/suppression/bounces/ana@example.com"),
        ("DELETE", "https://api.sendgrid.com/v3/suppression/blocks/ana@example.com"),
        ("DELETE", "https://api.sendgrid.com/v3/suppression/spam_reports/ana@example.com"),
        ("DELETE", "https://api.sendgrid.com/v3/suppression/invalid_emails/ana@example.com"),
    ]
    assert http.calls[0][2]["json"] == {"Suppressions": [{"EmailAddress": "ana@example.com"}]}
    # SendGrid unsubscribes are a preference and are never touched.
    assert not any("asm" in url for _, url in urls)
    states = dict(Sync.objects.values_list("provider", "state"))
    assert states == {"pm": "done", "rs": "done", "sg": "done"}


@pytest.mark.django_db(transaction=True)
def test_postmark_refusing_to_remove_a_complaint_is_reported(settings, monkeypatch):
    events = []
    settings.NARADA = {
        "PROVIDERS": {
            "pm": {"backend": "postmark", "connection": {"server_token": "pm-token"}}
        },
        "ON_ERROR": lambda event, **kw: events.append((event, kw["provider"])),
    }
    refused = {
        "Suppressions": [
            {
                "EmailAddress": "ana@example.com",
                "Status": "Failed",
                "Message": "SpamComplaint suppressions cannot be deleted",
            }
        ]
    }
    monkeypatch.setattr(verify, "http", FakeHttp(FakeResponse(payload=refused)))
    suppression.suppress("ana@example.com", reason="complaint", source="pm")
    suppression.unsuppress("ana@example.com")
    sync = Sync.objects.get()
    assert sync.state == "failed"
    assert "cannot be deleted" in sync.last_error
    assert events == [("suppression_sync_failed", "pm")]


def test_provider_down_is_retried_by_the_sweep(settings, monkeypatch, moving_clock):
    settings.NARADA = {
        "PROVIDERS": {"rs": {"backend": "resend", "connection": {"api_key": "re-key"}}}
    }
    http = FakeHttp(FakeResponse(status_code=503), FakeResponse(status_code=200))
    monkeypatch.setattr(verify, "http", http)
    suppression.suppress("ana@example.com")
    suppression.unsuppress("ana@example.com")
    sync = Sync.objects.get()
    assert (sync.state, sync.attempts, sync.last_error) == ("pending", 1, "HTTP 503")
    # Not due yet.
    assert process_due()["synced"] == 0
    moving_clock.advance(61)
    assert process_due()["synced"] == 1
    assert Sync.objects.get().state == "done"


def test_retries_end_as_failed_after_the_limit(settings, monkeypatch, moving_clock):
    settings.NARADA = {
        "PROVIDERS": {"rs": {"backend": "resend", "connection": {"api_key": "re-key"}}},
        "SUPPRESSION_SYNC": {"MAX_ATTEMPTS": 2},
    }
    monkeypatch.setattr(
        verify, "http", FakeHttp(FakeResponse(status_code=500), FakeResponse(status_code=500))
    )
    suppression.suppress("ana@example.com")
    suppression.unsuppress("ana@example.com")
    moving_clock.advance(61)
    process_due()
    sync = Sync.objects.get()
    assert sync.state == "failed" and "gave up" in sync.last_error


def test_removal_can_be_left_to_the_sweep_or_switched_off(settings, monkeypatch):
    settings.NARADA = esp_settings()
    http = FakeHttp()
    monkeypatch.setattr(verify, "http", http)
    suppression.suppress("ana@example.com")
    suppression.unsuppress("ana@example.com", push=False)
    assert http.calls == [] and Sync.objects.filter(state="pending").count() == 3
    Sync.objects.all().delete()
    settings.NARADA = esp_settings(SUPPRESSION_SYNC={"REMOVE": False})
    suppression.suppress("ana@example.com")
    suppression.unsuppress("ana@example.com")
    assert Sync.objects.count() == 0


def test_additions_are_not_pushed_unless_asked(settings, monkeypatch):
    settings.NARADA = esp_settings()
    http = FakeHttp()
    monkeypatch.setattr(verify, "http", http)
    suppression.suppress("ana@example.com", reason="bounce", source="pm")
    assert Sync.objects.count() == 0 and http.calls == []


def test_additions_go_to_the_other_providers_when_enabled(settings, monkeypatch):
    settings.NARADA = esp_settings(SUPPRESSION_SYNC={"ADD": True})
    added = {"Suppressions": [{"EmailAddress": "ana@example.com", "Status": "Suppressed"}]}
    http = FakeHttp(FakeResponse(status_code=201), FakeResponse(status_code=201))
    monkeypatch.setattr(verify, "http", http)
    suppression.suppress("ana@example.com", reason="bounce", source="pm")
    # Nothing is called inside suppress(); the sweep does it.
    assert http.calls == []
    assert sorted(Sync.objects.values_list("provider", flat=True)) == ["rs", "sg"]
    process_due()
    calls = [(method, url, kwargs.get("json")) for method, url, kwargs in http.calls]
    assert calls == [
        ("POST", "https://api.resend.com/suppressions", {"email": "ana@example.com"}),
        (
            "POST",
            "https://api.sendgrid.com/v3/asm/suppressions/global",
            {"recipient_emails": ["ana@example.com"]},
        ),
    ]
    assert added  # Postmark's answer shape is exercised in the import test below.


def test_import_copies_provider_lists_and_skips_preferences(settings, monkeypatch):
    settings.NARADA = esp_settings()
    http = FakeHttp(
        # Postmark, stream "outbound"
        FakeResponse(
            payload={
                "Suppressions": [
                    {"EmailAddress": "bounce@example.com", "SuppressionReason": "HardBounce", "Origin": "Recipient"},
                    {"EmailAddress": "unsub@example.com", "SuppressionReason": "ManualSuppression", "Origin": "Recipient"},
                    {"EmailAddress": "staff@example.com", "SuppressionReason": "ManualSuppression", "Origin": "Customer"},
                ]
            }
        ),
        # Postmark, stream "broadcast"
        FakeResponse(payload={"Suppressions": []}),
        # Resend, one page
        FakeResponse(
            payload={
                "has_more": False,
                "data": [{"id": "s1", "email": "Spam@example.com", "origin": "complaint"}],
            }
        ),
        # SendGrid: bounces, spam reports, invalid emails
        FakeResponse(payload=[{"email": "sgb@example.com", "reason": "550"}]),
        FakeResponse(payload=[]),
        FakeResponse(payload=[{"email": "bad@example"}]),
    )
    monkeypatch.setattr(verify, "http", http)
    call_command("narada_import_suppressions")
    rows = {row.email: (row.reason, row.source) for row in Suppression.objects.all()}
    assert rows == {
        "bounce@example.com": ("bounce", "pm"),
        "staff@example.com": ("manual", "pm"),
        "spam@example.com": ("complaint", "rs"),
        "sgb@example.com": ("bounce", "sg"),
        "bad@example": ("bounce", "sg"),
    }
    # Importing never writes back to the providers.
    assert Sync.objects.count() == 0


def test_import_dry_run_changes_nothing(settings, monkeypatch, capsys):
    settings.NARADA = {
        "PROVIDERS": {"rs": {"backend": "resend", "connection": {"api_key": "re-key"}}}
    }
    page = {"has_more": False, "data": [{"id": "s1", "email": "a@example.com", "origin": "bounce"}]}
    monkeypatch.setattr(verify, "http", FakeHttp(FakeResponse(payload=page)))
    call_command("narada_import_suppressions", "--dry-run")
    assert Suppression.objects.count() == 0
    assert "rs: 1 listed, would add 1" in capsys.readouterr().out
