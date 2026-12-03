"""Decisions a pre-send hook can return."""

from dataclasses import dataclass


@dataclass(frozen=True)
class Allow:
    """Send the envelope unchanged."""


@dataclass(frozen=True)
class Block:
    """Do not send; the deliveries are recorded as blocked with this reason."""

    reason: str = ""


@dataclass(frozen=True)
class Pause:
    """Not now: stays pending and is asked about again later (CAN_SEND only)."""

    reason: str = ""
    # Seconds until the next try; None uses CAN_SEND_PAUSE.
    retry_after: float | None = None


@dataclass(frozen=True)
class SendCheck:
    """What CAN_SEND is told about the send that is about to happen."""

    route: str
    # One address for a single delivery; empty for a chunk of a mailing.
    recipient: str = ""
    reference: str = ""
    tags: tuple = ()
    metadata: dict | None = None
    urgent: bool = False
    message_id: str = ""
    # Set when the send belongs to a mailing.
    mailing_id: str = ""
    mailing_reference: str = ""
    variant: str = ""


@dataclass(frozen=True)
class Rewrite:
    """Send to these recipients instead; None keeps the original list."""

    to: list | None = None
    cc: list | None = None
    bcc: list | None = None
