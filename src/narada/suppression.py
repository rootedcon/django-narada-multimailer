"""The single suppression list: undeliverable addresses, for every provider."""

import logging
from datetime import timedelta

from django.db import IntegrityError, transaction

from . import clock, conf, events
from .models import Suppression, SuppressionSync
from .signals import suppression_changed

logger = logging.getLogger("narada")

Reason = Suppression.Reason


def normalize(email):
    return (email or "").strip().lower()


def suppressed_among(emails):
    """Return the subset of these addresses that is suppressed, normalized."""
    wanted = {normalize(e) for e in emails if e}
    if not wanted:
        return set()
    found = Suppression.objects.filter(email__in=wanted, active=True)
    return set(found.values_list("email", flat=True))


def is_suppressed(email):
    return bool(suppressed_among([email]))


def get(email):
    """The suppression record of an address, active or not; None if never listed."""
    return Suppression.objects.filter(email=normalize(email)).first()


def _announce(email, action, reason, source, actor):
    def emit():
        suppression_changed.send_robust(
            sender=Suppression,
            email=email,
            action=action,
            reason=str(reason),
            source=source,
            actor=actor,
        )
        events.emit(
            f"suppression_{action}", email=email, reason=str(reason), source=source, actor=actor
        )

    transaction.on_commit(emit)


def suppress(email, reason=Reason.MANUAL, source="application", actor="", note="", detail=None):
    """Add an address; returns True if it was not already suppressed."""
    email = normalize(email)
    if not email:
        raise ValueError("An email address is required")
    values = {
        "active": True,
        "reason": reason,
        "source": source,
        "actor": actor,
        "note": note,
        "detail": detail,
        "created_at": clock.now(),
        "removed_at": None,
        "removed_by": "",
        "removed_note": "",
    }
    try:
        with transaction.atomic():
            _, created = Suppression.objects.get_or_create(email=email, defaults=values)
    except IntegrityError:
        created = False
    if not created:
        # Already listed: only a removed entry is brought back.
        revived = Suppression.objects.filter(email=email, active=False).update(**values)
        if not revived:
            return False
    logger.info("narada: suppressed %s (%s, from %s)", email, reason, source)
    _announce(email, "added", reason, source, actor)
    if conf.get("SUPPRESSION_SYNC")["ADD"]:
        # The provider that reported it already has it on its list.
        queue_sync(email, SuppressionSync.Action.ADD, skip=source)
    return True


def unsuppress(email, actor="", note="", push=True):
    """Allow an address again; returns True if it was suppressed."""
    email = normalize(email)
    row = Suppression.objects.filter(email=email, active=True).first()
    if row is None:
        return False
    updated = Suppression.objects.filter(pk=row.pk, active=True).update(
        active=False, removed_at=clock.now(), removed_by=actor, removed_note=note
    )
    if not updated:
        return False
    logger.info("narada: unsuppressed %s by %s", email, actor or "unknown")
    _announce(email, "removed", row.reason, row.source, actor)
    if conf.get("SUPPRESSION_SYNC")["REMOVE"]:
        rows = queue_sync(email, SuppressionSync.Action.REMOVE)
        if push:
            # Try now: a provider that still lists the address would refuse it.
            timeout = conf.seconds(conf.get("SYNC_ATTEMPT_TIMEOUT"))
            for sync in rows:
                run_sync(sync, timeout=timeout)
    return True


def _syncable_providers():
    """Declared providers whose ESP has a suppression API."""
    from .providers import get_provider, suppression_api

    found = []
    for name in conf.providers_config():
        provider = get_provider(name)
        if getattr(provider, "esp", "") in suppression_api.SUPPORTED:
            found.append(provider)
    return found


def queue_sync(email, action, skip=""):
    """Write down the change for each provider; the sweep carries it out."""
    now = clock.now()
    rows = []
    for provider in _syncable_providers():
        if provider.name == skip:
            continue
        rows.append(
            SuppressionSync.objects.create(
                email=email,
                provider=provider.name,
                action=action,
                next_due_at=now,
                created_at=now,
                updated_at=now,
            )
        )
    return rows


def run_sync(sync, timeout=None):
    """Carry one change to its provider; returns the resulting state."""
    from .providers import get_provider, suppression_api

    now = clock.now()
    lease = now + timedelta(seconds=(timeout or 30) + 30)
    # Claim by pushing the due time forward, so two sweeps do not both call.
    claimed = SuppressionSync.objects.filter(
        pk=sync.pk, state=SuppressionSync.State.PENDING, next_due_at__lte=now
    ).update(next_due_at=lease, attempts=sync.attempts + 1, updated_at=now)
    if not claimed:
        return None
    try:
        provider = get_provider(sync.provider)
    except Exception:
        provider = None
    operation = (
        suppression_api.add
        if sync.action == SuppressionSync.Action.ADD
        else suppression_api.remove
    )
    status, detail = operation(provider, sync.email, timeout=timeout)
    settings = conf.get("SUPPRESSION_SYNC")
    attempts = sync.attempts + 1
    if status == suppression_api.RETRY and attempts >= settings["MAX_ATTEMPTS"]:
        status, detail = suppression_api.FAILED, f"gave up after {attempts} tries: {detail}"
    if status == suppression_api.RETRY:
        delays = [conf.seconds(v) for v in conf.get("RETRY_DELAYS")] or [60]
        wait = delays[min(attempts - 1, len(delays) - 1)]
        SuppressionSync.objects.filter(pk=sync.pk).update(
            next_due_at=now + timedelta(seconds=wait), last_error=detail, updated_at=now
        )
        return SuppressionSync.State.PENDING
    state = (
        SuppressionSync.State.DONE
        if status == suppression_api.DONE
        else SuppressionSync.State.FAILED
    )
    SuppressionSync.objects.filter(pk=sync.pk).update(
        state=state, next_due_at=None, last_error=detail, updated_at=now
    )
    if state == SuppressionSync.State.FAILED:
        logger.error(
            "narada: could not %s %s at %s: %s", sync.action, sync.email, sync.provider, detail
        )
        events.emit(
            "suppression_sync_failed",
            email=sync.email,
            provider=sync.provider,
            action=sync.action,
            detail=detail,
        )
    return state


def run_due_syncs(limit=100):
    """Carry out every pending provider change that is due."""
    now = clock.now()
    due = SuppressionSync.objects.filter(
        state=SuppressionSync.State.PENDING, next_due_at__lte=now
    ).order_by("next_due_at")[:limit]
    timeout = conf.seconds(conf.get("ATTEMPT_TIMEOUT"))
    return sum(1 for sync in list(due) if run_sync(sync, timeout=timeout) is not None)


def import_from_provider(provider, dry_run=False):
    """Copy a provider's suppression list into ours; returns (seen, added)."""
    from .providers import suppression_api

    timeout = conf.seconds(conf.get("ATTEMPT_TIMEOUT"))
    seen = added = 0
    for email, reason, detail in suppression_api.listing(provider, timeout=timeout):
        if not email:
            continue
        seen += 1
        if dry_run:
            added += not is_suppressed(email)
            continue
        added += suppress(
            email, reason=reason, source=provider.name, note="imported", detail=detail
        )
    return seen, added
