"""Provider interface and the vocabulary of attempt results."""

from dataclasses import dataclass, field

# The provider accepted the message.
ACCEPTED = "accepted"
# Not accepted, provider-side and temporary: fail over, count for the breaker.
PROVIDER_ERROR = "provider_error"
# Not accepted because of the account, key or domain: fail over, cut at once.
ACCOUNT_ERROR = "account_error"
# The message itself is wrong: it would fail anywhere, do not fail over.
MESSAGE_ERROR = "message_error"
# The provider refuses this recipient.
RECIPIENT_REJECTED = "recipient_rejected"
# Unknown whether it was accepted: verify before sending elsewhere.
DOUBTFUL = "doubtful"
# This provider cannot send this message; another one might.
UNSUPPORTED = "unsupported"


@dataclass
class AttemptResult:
    result: str
    message_id: str = ""
    status_code: int | None = None
    error_type: str = ""
    error_detail: str = ""
    raw: str | None = None


@dataclass
class VerifyResult:
    """Answer to 'did you accept this message?': True, False or None (unknown)."""

    found: bool | None = None
    message_id: str = ""
    detail: str = ""
    # Set when verifying meant sending again (an idempotent replay).
    attempt: AttemptResult | None = None

    @classmethod
    def coerce(cls, value):
        if isinstance(value, cls):
            return value
        return cls(found=value)


@dataclass
class BatchResult:
    """Answer to one native batch request.

    ACCEPTED means the provider processed the request: `items` then holds one
    AttemptResult per message, in order. Any other result applies to them all.
    """

    result: str
    items: list = field(default_factory=list)
    status_code: int | None = None
    error_type: str = ""
    error_detail: str = ""
    raw: str | None = None
    # Seconds the provider asked us to wait (rate limit), when it said so.
    retry_after: float | None = None


@dataclass
class Outgoing:
    """One provider message: a single recipient plus its untracked copies."""

    correlation_id: str
    sender: str
    to: str
    subject: str = ""
    text: str = ""
    html: str = ""
    cc: list = field(default_factory=list)
    bcc: list = field(default_factory=list)
    reply_to: list = field(default_factory=list)
    attachments: list = field(default_factory=list)
    headers: dict = field(default_factory=dict)
    tags: list = field(default_factory=list)
    metadata: dict = field(default_factory=dict)
    # Options the route sets for this provider (stream, IP pool, sender...).
    options: dict = field(default_factory=dict)
    # Same key on every attempt, for providers that deduplicate requests.
    idempotency_key: str = ""

    def approximate_size(self):
        """Rough encoded size in bytes: attachments grow by a third in Base64."""
        size = len(self.text.encode()) + len(self.html.encode())
        size += sum(len(a.content) * 4 // 3 for a in self.attachments)
        return size


class Provider:
    """Base class: one configured way of handing a message to an ESP."""

    # Largest message accepted, in bytes; None when unknown.
    max_size = None
    # Messages per native batch request; 0 when there is no native batch.
    batch_limit = 0
    # Largest batch request, in bytes; None when unknown.
    batch_max_bytes = None
    # True when repeating a batch with the same key cannot send it twice.
    batch_replay_safe = False
    # Seconds to leave between two batch requests.
    batch_interval = 0

    def __init__(self, name, config=None):
        self.name = name
        self.config = dict(config or {})
        self.cost = self.config.get("cost_per_1000")
        if "max_size" in self.config:
            self.max_size = self.config["max_size"]
        if "batch_interval" in self.config:
            self.batch_interval = self.config["batch_interval"]

    def supports(self, outgoing):
        """Return why this provider cannot send the message, or None if it can."""
        if self.max_size is not None and outgoing.approximate_size() > self.max_size:
            return f"message larger than {self.max_size} bytes"
        return None

    def send(self, outgoing, timeout):
        raise NotImplementedError

    def batch_supports(self, outgoing):
        """Return why this message cannot travel in a batch, or None if it can."""
        return None

    def send_batch(self, outgoings, key, timeout):
        """Send different messages in one request; returns a BatchResult."""
        raise NotImplementedError

    def verify(self, delivery, options=None, build_outgoing=None, timeout=None):
        """Tell whether the provider has the message: VerifyResult or True/False/None."""
        return None
