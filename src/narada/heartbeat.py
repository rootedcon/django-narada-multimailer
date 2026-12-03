"""Heartbeat of the periodic sweep, for the application's own watchdog."""

from . import clock, conf
from .models import Heartbeat

NAME = "process_due"


def record(duration_ms, processed, purged=False):
    now = clock.now()
    values = {
        "last_run_at": now,
        "last_duration_ms": duration_ms,
        "last_processed": processed,
    }
    if purged:
        values["last_purge_at"] = now
    Heartbeat.objects.update_or_create(name=NAME, defaults=values)


def status():
    """Age of the last sweep and whether it is older than HEARTBEAT_MAX_AGE."""
    row = Heartbeat.objects.filter(name=NAME).first()
    max_age = conf.seconds(conf.get("HEARTBEAT_MAX_AGE"))
    if row is None or row.last_run_at is None:
        return {"last_run_at": None, "age": None, "max_age": max_age, "stale": True}
    age = (clock.now() - row.last_run_at).total_seconds()
    return {
        "last_run_at": row.last_run_at,
        "age": age,
        "max_age": max_age,
        "stale": age > max_age,
    }


def is_stale():
    return status()["stale"]
