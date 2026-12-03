"""Anonymous daily counters per provider and route."""

from datetime import timezone as dt_timezone

from django.db import IntegrityError, transaction
from django.db.models import F

from . import clock
from .models import DailyStat


def bump(provider, route, **counters):
    """Add to today's counters (UTC day) with atomic increments."""
    counters = {k: v for k, v in counters.items() if v}
    if not counters:
        return
    day = clock.now().astimezone(dt_timezone.utc).date()
    key = {"day": day, "provider": provider or "", "route": route}
    try:
        with transaction.atomic():
            row, _ = DailyStat.objects.get_or_create(**key)
    except IntegrityError:
        row = DailyStat.objects.get(**key)
    DailyStat.objects.filter(pk=row.pk).update(
        **{name: F(name) + amount for name, amount in counters.items()}
    )
