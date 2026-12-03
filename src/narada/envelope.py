"""Provider-neutral description of one email to send."""

from dataclasses import dataclass, field


@dataclass
class Attachment:
    filename: str
    content: bytes
    mimetype: str = "application/octet-stream"
    # Set a content id to embed the file inline (referenced as cid:<content_id>).
    content_id: str | None = None


@dataclass
class Envelope:
    to: list
    subject: str = ""
    text: str = ""
    html: str = ""
    sender: str | None = None
    cc: list = field(default_factory=list)
    bcc: list = field(default_factory=list)
    reply_to: list = field(default_factory=list)
    attachments: list = field(default_factory=list)
    headers: dict = field(default_factory=dict)
    route: str | None = None
    tags: list = field(default_factory=list)
    metadata: dict = field(default_factory=dict)
    priority: int = 0
    urgent: bool = False
    # Application key: two send() calls with the same key create one message.
    dedupe_key: str | None = None
    # Whatever lets the caller rebuild the email later (e.g. its own log id).
    reference: str = ""
    # Per-envelope overrides, in seconds; None inherits the route or global value.
    expires_after: float | None = None
    sync_budget: float | None = None
    track_copies: bool | None = None

    def __post_init__(self):
        if isinstance(self.to, str):
            self.to = [self.to]
        self.to = list(self.to)
        self.cc = list(self.cc)
        self.bcc = list(self.bcc)
        self.reply_to = list(self.reply_to)

    def validate(self):
        if not self.to:
            raise ValueError("Envelope needs at least one 'to' recipient")
        if not (self.text or self.html):
            raise ValueError("Envelope needs a text or an html body")
