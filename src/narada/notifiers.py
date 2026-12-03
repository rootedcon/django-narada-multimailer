"""Notifiers shipped with Narada: logging and plain email."""

import logging

from django.conf import settings
from django.core.mail import EmailMessage

from . import events

logger = logging.getLogger("narada.events")


def _describe(details):
    return ", ".join(f"{key}={value}" for key, value in sorted(details.items()))


class LoggingNotifier:
    """Writes every event to the 'narada.events' logger."""

    def __call__(self, name, **details):
        level = logging.ERROR if name in events.ERRORS else logging.INFO
        logger.log(level, "%s: %s", name, _describe(details))


class EmailNotifier:
    """Mails events to fixed recipients through Django's own email setup.

    It deliberately does not go through Narada: an alert about Narada must not
    depend on Narada working. Point `backend` at a different channel if you can.
    """

    def __init__(self, recipients, sender=None, backend=None, subject_prefix="[narada] "):
        self.recipients = list(recipients)
        self.sender = sender
        self.backend = backend
        self.subject_prefix = subject_prefix

    def __call__(self, name, **details):
        from django.core.mail import get_connection

        lines = [f"{key}: {value}" for key, value in sorted(details.items())]
        connection = get_connection(self.backend) if self.backend else None
        EmailMessage(
            subject=f"{self.subject_prefix}{name}",
            body="\n".join(lines) or name,
            from_email=self.sender or settings.DEFAULT_FROM_EMAIL,
            to=self.recipients,
            connection=connection,
        ).send()
