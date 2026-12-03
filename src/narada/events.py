"""Named events sent to the registered notifiers and to the error callback."""

import logging

from django.utils.module_loading import import_string

from . import conf

logger = logging.getLogger("narada")

# Events that mean something is wrong: these also go to ON_ERROR.
ERRORS = {
    "provider_cut",
    "provider_account_error",
    "doubtful_unresolved",
    "delivery_failed",
    "delivery_expired",
    "recipient_rejected",
    "suppression_sync_failed",
    "sweep_stale",
    "can_send_failed",
    "bounce_rate_high",
}
# Events that only inform.
INFO = {
    "provider_recovered",
    "failover_used",
    "doubtful_resolved",
    "suppression_added",
    "suppression_removed",
}
ALL = ERRORS | INFO


def _notifiers():
    """Build the configured notifiers as (instance, wanted event names or None)."""
    built = []
    for entry in conf.get("NOTIFIERS") or []:
        wanted = None
        options = {}
        target = entry
        if isinstance(entry, dict):
            options = {k: v for k, v in entry.items() if k not in ("class", "events")}
            wanted = entry.get("events")
            target = entry["class"]
        if isinstance(target, str):
            target = import_string(target)
        instance = target(**options) if isinstance(target, type) else target
        built.append((instance, set(wanted) if wanted is not None else None))
    return built


def emit(name, **details):
    """Send an event; a notifier that fails never breaks the caller."""
    if name in ERRORS:
        callback = conf.load_callable(conf.get("ON_ERROR"))
        if callback is not None:
            try:
                callback(name, **details)
            except Exception:
                logger.exception("narada: ON_ERROR callback failed")
    try:
        notifiers = _notifiers()
    except Exception:
        logger.exception("narada: NOTIFIERS setting is not usable")
        return
    for notifier, wanted in notifiers:
        if wanted is not None and name not in wanted:
            continue
        try:
            notifier(name, **details)
        except Exception:
            logger.exception("narada: notifier %r failed", notifier)
