"""Provider circuit breaker, stored in the database so every process shares it."""

from datetime import timedelta

from django.db import IntegrityError, transaction
from django.db.models import F, Q

from . import clock, conf
from .models import ProviderState


def load():
    """All breaker rows by provider name: one query per send."""
    return {row.name: row for row in ProviderState.objects.all()}


def allow(name, states):
    """Whether a provider may be tried now; claims the probe after a cooldown."""
    row = states.get(name)
    if row is None or row.open_until is None:
        return True
    now = clock.now()
    if row.open_until > now:
        return False
    # Cooldown over: only one process at a time sends the probe.
    probe_timeout = conf.seconds(conf.get("BREAKER")["PROBE_TIMEOUT"])
    stale = now - timedelta(seconds=probe_timeout)
    claimed = ProviderState.objects.filter(
        Q(probing_since__isnull=True) | Q(probing_since__lte=stale), pk=row.pk
    ).update(probing_since=now, updated_at=now)
    return bool(claimed)


def record_success(name, states):
    """Close the breaker; writes only when there was something to clear."""
    row = states.get(name)
    if row is None:
        return False
    dirty = (
        row.consecutive_failures
        or row.open_until
        or row.account_strikes
        or row.probing_since
    )
    if not dirty:
        return False
    was_open = row.open_until is not None
    ProviderState.objects.filter(pk=row.pk).update(
        consecutive_failures=0,
        open_until=None,
        reason="",
        account_strikes=0,
        probing_since=None,
        updated_at=clock.now(),
    )
    return was_open


def _row(name):
    try:
        with transaction.atomic():
            row, _ = ProviderState.objects.get_or_create(
                name=name, defaults={"updated_at": clock.now()}
            )
    except IntegrityError:
        row = ProviderState.objects.get(name=name)
    return row


def record_failure(name, reason="", account=False):
    """Count a failure; return the reopening time if the provider is now cut."""
    settings = conf.get("BREAKER")
    now = clock.now()
    row = _row(name)
    if account:
        # Account faults do not heal alone: cut at once, doubling each time.
        base = conf.seconds(settings["ACCOUNT_COOLDOWN"])
        top = conf.seconds(settings["ACCOUNT_COOLDOWN_MAX"])
        cooldown = min(base * (2**row.account_strikes), top)
        until = now + timedelta(seconds=cooldown)
        ProviderState.objects.filter(pk=row.pk).update(
            consecutive_failures=F("consecutive_failures") + 1,
            account_strikes=F("account_strikes") + 1,
            open_until=until,
            reason=reason[:2000],
            probing_since=None,
            updated_at=now,
        )
        return until
    ProviderState.objects.filter(pk=row.pk).update(
        consecutive_failures=F("consecutive_failures") + 1, updated_at=now
    )
    row.refresh_from_db()
    # A failed probe reopens at once; otherwise wait for the threshold.
    was_probing = row.probing_since is not None
    if row.consecutive_failures >= settings["FAILURES"] or was_probing:
        until = now + timedelta(seconds=conf.seconds(settings["COOLDOWN"]))
        ProviderState.objects.filter(pk=row.pk).update(
            open_until=until, reason=reason[:2000], probing_since=None, updated_at=now
        )
        return until
    return None
