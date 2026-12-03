import uuid

from django.db import models


class MailingRecord(models.Model):
    """One bulk send: variants (one Message each) and many recipients."""

    uid = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    route = models.CharField(max_length=100)
    dedupe_key = models.CharField(max_length=255, null=True, blank=True, unique=True)
    reference = models.CharField(max_length=255, blank=True)
    # Provider chosen once for the whole mailing; others only on failure.
    preferred_provider = models.CharField(max_length=100, blank=True)
    total = models.PositiveIntegerField(default=0)
    # Chunks wait until this moment (rate limit, every provider cut).
    next_due_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField()

    class Meta:
        verbose_name = "mailing"

    def __str__(self):
        return f"{self.uid} ({self.total})"


class Message(models.Model):
    """One call to send(), or one variant of a mailing: the shared content."""

    uid = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    mailing = models.ForeignKey(
        MailingRecord, null=True, blank=True, on_delete=models.CASCADE,
        related_name="messages",
    )
    # Name of the variant inside its mailing (e.g. a language code).
    variant = models.CharField(max_length=100, blank=True)
    # Subject, body and headers hold {{variable}} placeholders per delivery.
    is_template = models.BooleanField(default=False)
    route = models.CharField(max_length=100)
    sender = models.CharField(max_length=320)
    subject = models.TextField(blank=True)
    cc = models.JSONField(default=list, blank=True)
    bcc = models.JSONField(default=list, blank=True)
    reply_to = models.JSONField(default=list, blank=True)
    headers = models.JSONField(default=dict, blank=True)
    tags = models.JSONField(default=list, blank=True)
    metadata = models.JSONField(default=dict, blank=True)
    priority = models.IntegerField(default=0)
    urgent = models.BooleanField(default=False)
    dedupe_key = models.CharField(max_length=255, null=True, blank=True, unique=True)
    reference = models.CharField(max_length=255, blank=True)
    # {"text": ..., "html": ...}; removed by the retention rules.
    body = models.JSONField(null=True, blank=True)
    # [{"filename", "path", "mimetype", "content_id", "size"}], files in storage.
    attachments = models.JSONField(default=list, blank=True)
    body_purged_at = models.DateTimeField(null=True, blank=True)
    # cc/bcc addresses left out because they were suppressed.
    dropped_copies = models.JSONField(default=list, blank=True)
    created_at = models.DateTimeField()
    # Set when no delivery of this message is live any more.
    finished_at = models.DateTimeField(null=True, blank=True, db_index=True)
    finished_ok = models.BooleanField(null=True)

    class Meta:
        indexes = [models.Index(fields=["route", "finished_at"])]

    def __str__(self):
        return f"{self.uid} {self.subject[:40]}"


class MailingChunk(models.Model):
    """One native batch request: its deliveries and its idempotency key."""

    class State(models.TextChoices):
        SENDING = "sending"
        DONE = "done"
        DOUBTFUL = "doubtful"
        FAILED = "failed"
        # Its deliveries were handed to the one-by-one path.
        RELEASED = "released"

    # Sent as the idempotency key where the provider has one.
    uid = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    mailing = models.ForeignKey(
        MailingRecord, on_delete=models.CASCADE, related_name="chunks"
    )
    message = models.ForeignKey(
        Message, on_delete=models.CASCADE, related_name="chunks"
    )
    provider = models.CharField(max_length=100)
    state = models.CharField(max_length=10, choices=State.choices, default=State.SENDING)
    size = models.PositiveIntegerField(default=0)
    accepted = models.PositiveIntegerField(default=0)
    requests = models.PositiveIntegerField(default=0)
    verify_step = models.PositiveIntegerField(default=0)
    next_due_at = models.DateTimeField(null=True, blank=True)
    claimed_at = models.DateTimeField(null=True, blank=True)
    duration_ms = models.PositiveIntegerField(default=0)
    # Detail of the last request that was not a clean success.
    error = models.JSONField(null=True, blank=True)
    created_at = models.DateTimeField()
    updated_at = models.DateTimeField()

    class Meta:
        indexes = [models.Index(fields=["state", "next_due_at"])]


class Delivery(models.Model):
    """One recipient of a message: the unit of state and of tracking."""

    class State(models.TextChoices):
        PENDING = "pending"
        SENDING = "sending"
        SENT = "sent"
        DOUBTFUL = "doubtful"
        FAILED = "failed"
        BLOCKED = "blocked"
        SUPPRESSED = "suppressed"
        EXPIRED = "expired"

    class Kind(models.TextChoices):
        TO = "to"
        BCC = "bcc"

    LIVE_STATES = (State.PENDING, State.SENDING, State.DOUBTFUL)
    ERROR_STATES = (State.FAILED, State.EXPIRED)

    message = models.ForeignKey(
        Message, on_delete=models.CASCADE, related_name="deliveries"
    )
    correlation_id = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    recipient = models.CharField(max_length=320, db_index=True)
    # Mailing recipients: their own values, reference and dedupe key.
    variables = models.JSONField(null=True, blank=True)
    reference = models.CharField(max_length=255, blank=True)
    dedupe_key = models.CharField(max_length=255, null=True, blank=True, unique=True)
    # Waiting to leave in a native batch instead of one by one.
    batchable = models.BooleanField(default=False)
    # Batch request that carries, or carried, this delivery.
    chunk = models.ForeignKey(
        MailingChunk, null=True, blank=True, on_delete=models.SET_NULL,
        related_name="deliveries",
    )
    # True while the chunk, not the delivery, decides what happens next.
    in_chunk = models.BooleanField(default=False)
    kind = models.CharField(max_length=3, choices=Kind.choices, default=Kind.TO)
    # Only the first "to" delivery carries the untracked cc/bcc copies.
    carries_copies = models.BooleanField(default=False)
    # What Narada did.
    state = models.CharField(
        max_length=10, choices=State.choices, default=State.PENDING
    )
    state_reason = models.TextField(blank=True)
    # What the provider reported afterwards: normalized summary and raw payload.
    outcome = models.CharField(max_length=20, blank=True)
    outcome_raw = models.JSONField(null=True, blank=True)
    outcome_at = models.DateTimeField(null=True, blank=True)
    # Provider that accepted the message, or the one being tried or verified.
    provider = models.CharField(max_length=100, blank=True)
    provider_message_id = models.CharField(max_length=255, blank=True)
    preferred_provider = models.CharField(max_length=100, blank=True)
    attempts_count = models.PositiveIntegerField(default=0)
    # Providers already tried in the current pass over the route.
    tried_providers = models.JSONField(default=list, blank=True)
    route_cycle = models.PositiveIntegerField(default=0)
    verify_step = models.PositiveIntegerField(default=0)
    next_due_at = models.DateTimeField(null=True, blank=True)
    expires_at = models.DateTimeField()
    claimed_at = models.DateTimeField(null=True, blank=True)
    sent_at = models.DateTimeField(null=True, blank=True)
    # Full detail of the last error, kept until the retention rules remove it.
    error = models.JSONField(null=True, blank=True)
    created_at = models.DateTimeField()
    updated_at = models.DateTimeField(db_index=True)

    class Meta:
        verbose_name_plural = "deliveries"
        indexes = [
            models.Index(fields=["state", "next_due_at"]),
            models.Index(fields=["message", "batchable", "state"]),
        ]

    def __str__(self):
        return f"{self.correlation_id} {self.recipient} [{self.state}]"


class Attempt(models.Model):
    """One try against one provider."""

    delivery = models.ForeignKey(
        Delivery, on_delete=models.CASCADE, related_name="attempts"
    )
    number = models.PositiveIntegerField()
    provider = models.CharField(max_length=100)
    result = models.CharField(max_length=20)
    status_code = models.IntegerField(null=True, blank=True)
    error_type = models.CharField(max_length=200, blank=True)
    error_detail = models.TextField(blank=True)
    # Complete provider response, when there was one.
    response_raw = models.TextField(null=True, blank=True)
    provider_message_id = models.CharField(max_length=255, blank=True)
    duration_ms = models.PositiveIntegerField(default=0)
    started_at = models.DateTimeField()

    class Meta:
        ordering = ["number"]


class ProviderState(models.Model):
    """Circuit breaker state, shared by every process through the database."""

    name = models.CharField(max_length=100, unique=True)
    consecutive_failures = models.PositiveIntegerField(default=0)
    # The provider is skipped until this moment.
    open_until = models.DateTimeField(null=True, blank=True)
    reason = models.TextField(blank=True)
    # Account faults seen in a row: each one doubles the cooldown.
    account_strikes = models.PositiveIntegerField(default=0)
    # Claimed by the process that is sending the probe after a cooldown.
    probing_since = models.DateTimeField(null=True, blank=True)
    # Last day a high bounce rate was reported, to alert once a day.
    bounce_alert_day = models.DateField(null=True, blank=True)
    updated_at = models.DateTimeField()

    def __str__(self):
        return self.name


class DailyStat(models.Model):
    """Anonymous counters per day, provider and route; they outlive the purge."""

    day = models.DateField()
    provider = models.CharField(max_length=100, blank=True)
    route = models.CharField(max_length=100)
    attempts = models.PositiveIntegerField(default=0)
    attempt_errors = models.PositiveIntegerField(default=0)
    sent = models.PositiveIntegerField(default=0)
    failovers = models.PositiveIntegerField(default=0)
    doubtful = models.PositiveIntegerField(default=0)
    failed = models.PositiveIntegerField(default=0)
    blocked = models.PositiveIntegerField(default=0)
    suppressed = models.PositiveIntegerField(default=0)
    expired = models.PositiveIntegerField(default=0)
    delivered = models.PositiveIntegerField(default=0)
    bounced = models.PositiveIntegerField(default=0)
    complained = models.PositiveIntegerField(default=0)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["day", "provider", "route"], name="narada_dailystat_unique"
            )
        ]


class Heartbeat(models.Model):
    """When the periodic sweep last ran."""

    name = models.CharField(max_length=50, unique=True)
    last_run_at = models.DateTimeField(null=True, blank=True)
    last_duration_ms = models.PositiveIntegerField(default=0)
    last_processed = models.PositiveIntegerField(default=0)
    last_purge_at = models.DateTimeField(null=True, blank=True)


class DeliveryEvent(models.Model):
    """What a provider reported about a delivery, as received from its webhook."""

    delivery = models.ForeignKey(
        Delivery, on_delete=models.CASCADE, related_name="events"
    )
    provider = models.CharField(max_length=100)
    event_type = models.CharField(max_length=20)
    reject_reason = models.CharField(max_length=20, blank=True)
    # Provider's own event id; empty when it does not send one.
    event_id = models.CharField(max_length=255, blank=True)
    recipient = models.CharField(max_length=320, blank=True)
    description = models.TextField(blank=True)
    mta_response = models.TextField(blank=True)
    occurred_at = models.DateTimeField(null=True, blank=True)
    # Complete payload from the provider.
    raw = models.JSONField(null=True, blank=True)
    created_at = models.DateTimeField(db_index=True)

    class Meta:
        ordering = ["created_at", "pk"]
        constraints = [
            models.UniqueConstraint(
                fields=["provider", "event_id"],
                condition=~models.Q(event_id=""),
                name="narada_event_unique_id",
            )
        ]


class Suppression(models.Model):
    """One address Narada will not send to, whatever the provider."""

    class Reason(models.TextChoices):
        BOUNCE = "bounce"
        COMPLAINT = "complaint"
        REJECTED = "rejected"
        MANUAL = "manual"

    # Lower-cased address.
    email = models.CharField(max_length=320, unique=True)
    active = models.BooleanField(default=True, db_index=True)
    reason = models.CharField(max_length=10, choices=Reason.choices)
    # Where it came from: a provider name, "application", "import"...
    source = models.CharField(max_length=100, blank=True)
    # Who did it, as the application identifies people.
    actor = models.CharField(max_length=255, blank=True)
    note = models.TextField(blank=True)
    detail = models.JSONField(null=True, blank=True)
    created_at = models.DateTimeField()
    removed_at = models.DateTimeField(null=True, blank=True)
    removed_by = models.CharField(max_length=255, blank=True)
    removed_note = models.TextField(blank=True)

    def __str__(self):
        return f"{self.email} ({self.reason})"


class SuppressionSync(models.Model):
    """One change to carry to a provider's own suppression list."""

    class Action(models.TextChoices):
        ADD = "add"
        REMOVE = "remove"

    class State(models.TextChoices):
        PENDING = "pending"
        DONE = "done"
        FAILED = "failed"

    email = models.CharField(max_length=320)
    provider = models.CharField(max_length=100)
    action = models.CharField(max_length=6, choices=Action.choices)
    state = models.CharField(max_length=7, choices=State.choices, default=State.PENDING)
    attempts = models.PositiveIntegerField(default=0)
    next_due_at = models.DateTimeField(null=True, blank=True)
    last_error = models.TextField(blank=True)
    created_at = models.DateTimeField()
    updated_at = models.DateTimeField()

    class Meta:
        indexes = [models.Index(fields=["state", "next_due_at"])]
