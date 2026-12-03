"""Single source of the current time, so tests can move it."""

from django.utils import timezone


def now():
    return timezone.now()
