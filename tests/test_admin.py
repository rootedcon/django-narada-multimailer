import pytest
from django.contrib import admin
from django.urls import reverse

from narada import Envelope, suppression
from narada.mailer import send
from narada.models import Delivery, Message, ProviderState, Suppression

pytestmark = pytest.mark.django_db


@pytest.fixture
def staff(client, django_user_model):
    user = django_user_model.objects.create_superuser("root", "root@example.com", "pw")
    client.force_login(user)
    return client


def test_models_are_registered_when_the_admin_is_switched_on():
    assert admin.site.is_registered(Delivery)
    assert admin.site.is_registered(Suppression)


def test_admin_pages_render(staff):
    send(Envelope(to=["ana@example.com"], subject="Hello", text="Body"))
    suppression.suppress("bad@example.com", reason="bounce", source="p1")
    delivery = Delivery.objects.get()
    for name in ("message", "delivery", "suppression", "providerstate", "dailystat", "suppressionsync"):
        assert staff.get(reverse(f"admin:narada_{name}_changelist")).status_code == 200
    detail = reverse("admin:narada_delivery_change", args=[delivery.pk])
    assert staff.get(detail).status_code == 200
    message = reverse("admin:narada_message_change", args=[Message.objects.get().pk])
    assert staff.get(message).status_code == 200


def test_suppressing_from_the_admin_records_who_did_it(staff):
    response = staff.post(
        reverse("admin:narada_suppression_add"),
        {"email": "Ana@Example.com", "reason": "manual", "note": "asked by phone"},
    )
    assert response.status_code == 302
    row = suppression.get("ana@example.com")
    assert (row.source, row.actor, row.note) == ("admin", "root", "asked by phone")


def test_unsuppress_action_keeps_the_history(staff):
    suppression.suppress("ana@example.com")
    row = suppression.get("ana@example.com")
    staff.post(
        reverse("admin:narada_suppression_changelist"),
        {"action": "unsuppress_selected", "_selected_action": [row.pk]},
    )
    row.refresh_from_db()
    assert (row.active, row.removed_by) == (False, "root")


def test_close_breaker_action(staff, moving_clock):
    state = ProviderState.objects.create(
        name="p1", consecutive_failures=5, open_until=moving_clock.now(), updated_at=moving_clock.now()
    )
    staff.post(
        reverse("admin:narada_providerstate_changelist"),
        {"action": "close_breaker", "_selected_action": [state.pk]},
    )
    state.refresh_from_db()
    assert state.open_until is None and state.consecutive_failures == 0
