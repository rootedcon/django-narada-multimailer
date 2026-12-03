"""Mailings: one bulk send made of variants and recipients, sent in native batches.

The application hands over VARIANTS (one per language: subject, body and headers
with {{variable}} placeholders) and RECIPIENTS (address, variant, values). Narada
keeps each variant once, picks one provider for the whole mailing and sends it in
chunks sized for that provider. Whatever a chunk cannot settle goes on through
the ordinary one-by-one path, with failover.
"""

import logging
import time
from collections import Counter
from dataclasses import dataclass, field
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.db.models import F, Q

from . import breaker, clock, conf, render, retention, stats, suppression
from .envelope import Envelope
from .hooks import Allow, Block, Rewrite
from .models import Attempt, Delivery, MailingChunk, MailingRecord, Message
from .providers import base as results
from .providers import get_provider

logger = logging.getLogger("narada")

State = Delivery.State
ChunkState = MailingChunk.State

# Rows written or looked up per query when a mailing is recorded.
_SLICE = 500
# Wait before looking again when no provider of the route is available.
_NO_PROVIDER_WAIT = 60


@dataclass
class Variant:
    """One version of the content, e.g. one language."""

    subject: str
    text: str = ""
    html: str = ""
    headers: dict = field(default_factory=dict)
    attachments: list = field(default_factory=list)


@dataclass
class Recipient:
    email: str
    variant: str
    variables: dict = field(default_factory=dict)
    # Whatever lets the caller match results to its own records.
    reference: str = ""
    # Application key: the same key is never recorded twice.
    dedupe_key: str | None = None


@dataclass
class Mailing:
    variants: dict
    recipients: list
    sender: str | None = None
    reply_to: list = field(default_factory=list)
    route: str | None = None
    tags: list = field(default_factory=list)
    metadata: dict = field(default_factory=dict)
    priority: int = 0
    dedupe_key: str | None = None
    reference: str = ""
    expires_after: float | None = None

    def validate(self):
        if not self.variants:
            raise ValueError("Mailing needs at least one variant")
        for name, variant in self.variants.items():
            if not (variant.text or variant.html):
                raise ValueError(f"Variant '{name}' needs a text or an html body")


@dataclass
class MailingProblem:
    recipient: str
    state: str
    reason: str
    reference: str = ""
    correlation_id: str = ""


@dataclass
class MailingResult:
    mailing_id: str
    total: int = 0
    # Deliveries per state.
    counts: dict = field(default_factory=dict)
    # Recipients skipped because their dedupe key already existed.
    duplicates: int = 0
    # True when the mailing's own dedupe key matched an existing mailing.
    duplicate: bool = False
    # Recipients that will never be sent, known when the mailing was recorded.
    problems: list = field(default_factory=list)

    @property
    def finished(self):
        return not any(self.counts.get(s) for s in Delivery.LIVE_STATES)


def _status(record, **extra):
    rows = Delivery.objects.filter(message__mailing=record)
    counts = Counter(rows.values_list("state", flat=True))
    return MailingResult(
        mailing_id=str(record.uid),
        total=record.total,
        counts={str(k): v for k, v in counts.items()},
        **extra,
    )


def get_mailing(mailing_id):
    """Progress of a mailing by its id; None if unknown."""
    import uuid

    try:
        mailing_id = uuid.UUID(str(mailing_id))
    except ValueError:
        return None
    record = MailingRecord.objects.filter(uid=mailing_id).first()
    return _status(record) if record else None


def _slices(items):
    items = list(items)
    for start in range(0, len(items), _SLICE):
        yield items[start : start + _SLICE]


# -------------------------------------------------------------------- record


def _apply_hook(hook, spec, variant, recipient):
    """Run PRE_SEND for one recipient: returns (address, block reason)."""
    envelope = Envelope(
        to=[recipient.email],
        subject=variant.subject,
        text=variant.text,
        html=variant.html,
        sender=spec.sender,
        route=spec.route,
        tags=list(spec.tags),
        metadata=dict(spec.metadata),
        reference=recipient.reference or spec.reference,
    )
    decision = hook(envelope)
    if isinstance(decision, Block):
        return recipient.email, decision.reason or "blocked by the pre-send hook"
    if isinstance(decision, Rewrite):
        if decision.to is not None:
            if len(decision.to) != 1:
                return recipient.email, "the pre-send hook left no single recipient"
            return decision.to[0], None
    elif decision is not None and not isinstance(decision, Allow):
        raise TypeError("PRE_SEND must return Allow, Block, Rewrite or None")
    return recipient.email, None


def _variable_problem(recipient, needed, in_headers):
    """Why this recipient's values cannot fill the variant, or ''."""
    values = recipient.variables or {}
    missing = sorted(name for name in needed if name not in values)
    if missing:
        return "missing variables: " + ", ".join(missing)
    for name in in_headers:
        value = values[name]
        if isinstance(value, str) and ("\r" in value or "\n" in value):
            return f"variable '{name}' has a line break and is used in a header"
    return ""


def send_mailing(mailer, spec):
    """Record a mailing; nothing is sent here, process_due sends the chunks."""
    spec.validate()
    route = conf.get_route(spec.route)
    if spec.dedupe_key:
        existing = MailingRecord.objects.filter(dedupe_key=spec.dedupe_key).first()
        if existing is not None:
            return _status(existing, duplicate=True)

    recipients = [r if isinstance(r, Recipient) else Recipient(**r) for r in spec.recipients]
    unknown = sorted({r.variant for r in recipients if r.variant not in spec.variants})
    if unknown:
        raise ValueError(f"Recipients use undeclared variants: {unknown}")

    needed, in_headers = {}, {}
    for name, variant in spec.variants.items():
        header_values = [str(v) for v in variant.headers.values()]
        in_headers[name] = render.placeholders(variant.subject, *header_values)
        needed[name] = in_headers[name] | render.placeholders(variant.text, variant.html)

    # Recipient keys already recorded, by this mailing or an earlier one.
    seen_keys = set()
    for chunk in _slices({r.dedupe_key for r in recipients if r.dedupe_key}):
        seen_keys.update(
            Delivery.objects.filter(dedupe_key__in=chunk).values_list("dedupe_key", flat=True)
        )
    duplicates = 0
    hook = conf.load_callable(conf.get("PRE_SEND"))
    prepared = []
    for recipient in recipients:
        if recipient.dedupe_key:
            if recipient.dedupe_key in seen_keys:
                duplicates += 1
                continue
            seen_keys.add(recipient.dedupe_key)
        address, blocked = recipient.email, None
        if hook is not None:
            address, blocked = _apply_hook(hook, spec, spec.variants[recipient.variant], recipient)
        prepared.append((recipient, address, blocked))

    suppressed = set()
    for chunk in _slices({address for _, address, _ in prepared}):
        suppressed |= suppression.suppressed_among(chunk)

    now = clock.now()
    expires_after = spec.expires_after
    if expires_after is None:
        expires_after = conf.seconds(route.setting("MAILING_EXPIRES_AFTER"))
    expires_at = now + timedelta(seconds=expires_after)
    order = mailer._ordered_names(route)

    with transaction.atomic():
        record = MailingRecord.objects.create(
            route=route.name,
            dedupe_key=spec.dedupe_key or None,
            reference=spec.reference,
            preferred_provider=order[0] if order else "",
            total=len(prepared),
            created_at=now,
        )
        messages = {}
        for name, variant in spec.variants.items():
            messages[name] = Message.objects.create(
                mailing=record,
                variant=name,
                is_template=True,
                route=route.name,
                sender=spec.sender or settings.DEFAULT_FROM_EMAIL,
                subject=variant.subject,
                reply_to=list(spec.reply_to),
                headers={k: str(v) for k, v in variant.headers.items()},
                tags=list(spec.tags),
                metadata=dict(spec.metadata),
                priority=spec.priority,
                reference=spec.reference,
                body={"text": variant.text, "html": variant.html},
                created_at=now,
            )
        rows = []
        for recipient, address, blocked in prepared:
            if blocked:
                state, reason = State.BLOCKED, blocked
            elif "@" not in address:
                state, reason = State.FAILED, "not an email address"
            elif suppression.normalize(address) in suppressed:
                state, reason = State.SUPPRESSED, "address on the suppression list"
            else:
                problem = _variable_problem(
                    recipient, needed[recipient.variant], in_headers[recipient.variant]
                )
                state, reason = (State.FAILED, problem) if problem else (State.PENDING, "")
            pending = state == State.PENDING
            rows.append(
                Delivery(
                    message=messages[recipient.variant],
                    recipient=address,
                    variables=dict(recipient.variables or {}) if pending else None,
                    reference=recipient.reference,
                    dedupe_key=recipient.dedupe_key or None,
                    batchable=pending,
                    state=state,
                    state_reason=reason,
                    preferred_provider=record.preferred_provider,
                    next_due_at=now if pending else None,
                    expires_at=expires_at,
                    created_at=now,
                    updated_at=now,
                )
            )
        Delivery.objects.bulk_create(rows, batch_size=_SLICE)

    stopped = [row for row in rows if row.state != State.PENDING]
    for state, amount in Counter(row.state for row in stopped).items():
        stats.bump("", route.name, **{_COUNTER[state]: amount})
    for row in stopped:
        mailer._notify(row, row.message, row.state, "", row.state_reason)
    for name, variant in spec.variants.items():
        message = messages[name]
        live = any(r.state == State.PENDING and r.message is message for r in rows)
        if live and variant.attachments:
            mailer._store_attachments(message, variant.attachments)
        retention.finalize_message(message.pk)
    if len(stopped) < len(rows):
        mailer._wake()
    return MailingResult(
        mailing_id=str(record.uid),
        total=record.total,
        counts={str(k): v for k, v in Counter(row.state for row in rows).items()},
        duplicates=duplicates,
        problems=[
            MailingProblem(
                recipient=row.recipient,
                state=str(row.state),
                reason=row.state_reason,
                reference=row.reference,
                correlation_id=str(row.correlation_id),
            )
            for row in stopped
        ],
    )


_COUNTER = {
    State.SENT: "sent",
    State.DOUBTFUL: "doubtful",
    State.FAILED: "failed",
    State.BLOCKED: "blocked",
    State.SUPPRESSED: "suppressed",
    State.EXPIRED: "expired",
}


# --------------------------------------------------------------------- sweep


def run_due(mailer, now):
    """Send the chunks that are due; returns how many batch requests were made."""
    budget = conf.get("MAILING_CHUNKS_PER_RUN")
    pace = {}
    used = _resolve_chunks(mailer, now, pace)
    waiting = (
        Delivery.objects.filter(
            state=State.PENDING, batchable=True, in_chunk=False, next_due_at__lte=now
        )
        .filter(
            Q(message__mailing__next_due_at__isnull=True)
            | Q(message__mailing__next_due_at__lte=now)
        )
        .order_by("-message__priority", "message_id")
        .values_list("message_id", "message__priority")
        .distinct()
    )
    for message_id, _ in list(waiting):
        message = Message.objects.select_related("mailing").get(pk=message_id)
        while used < budget:
            outcome, requests_made = _send_chunk(mailer, message, pace)
            used += requests_made
            if outcome != "ok":
                break
        if used >= budget:
            break
    return used


def _pause(provider, pace):
    """Leave the provider's interval between two batch requests of this run."""
    last = pace.get(provider.name)
    if last is not None and provider.batch_interval:
        wait = provider.batch_interval - (time.monotonic() - last)
        if wait > 0:
            time.sleep(wait)
    pace[provider.name] = time.monotonic()


def _verify_delays(route):
    return [conf.seconds(v) for v in route.setting("VERIFY_DELAYS")] or [0]


def _build(mailer, message, rows, options, attachments):
    """Outgoing messages for these rows; a row that cannot be rendered fails."""
    built = []
    for row in rows:
        row.message = message
        try:
            outgoing = mailer._outgoing(row, message, attachments=attachments)
        except (KeyError, ValueError) as exc:
            Delivery.objects.filter(pk=row.pk).update(in_chunk=False, batchable=False)
            mailer._transition(
                row, State.FAILED, reason=f"cannot render: {exc}", next_due_at=None
            )
            continue
        outgoing.options = options
        built.append((row, outgoing))
    return built


def _release(rows, *, batchable, reason, due, tried=None, preferred=None):
    """Hand rows back as pending: to the chunk sweep or to the one-by-one path."""
    fields = {
        "state": State.PENDING,
        "state_reason": reason,
        "in_chunk": False,
        "batchable": batchable,
        "next_due_at": due,
        "updated_at": clock.now(),
    }
    if tried is not None:
        fields["tried_providers"] = tried
    if preferred is not None:
        fields["preferred_provider"] = preferred
    for ids in _slices([row.pk for row in rows]):
        Delivery.objects.filter(pk__in=ids, in_chunk=True).update(**fields)


def _block(mailer, message, rows, reason, route):
    """CAN_SEND refused: these deliveries are closed as blocked."""
    now = clock.now()
    for ids in _slices([row.pk for row in rows]):
        Delivery.objects.filter(pk__in=ids).update(
            state=State.BLOCKED, state_reason=reason, in_chunk=False, batchable=False,
            next_due_at=None, updated_at=now,
        )
    stats.bump("", route.name, blocked=len(rows))
    for row in rows:
        previous, row.state, row.message = row.state, State.BLOCKED, message
        mailer._notify(row, message, State.BLOCKED, previous, reason)
    retention.finalize_message(message.pk)


def _send_chunk(mailer, message, pace):
    """Claim and send one chunk of a variant: returns (outcome, requests made)."""
    now = clock.now()
    record = message.mailing
    route = conf.get_route(message.route, fallback=True)
    waiting = Delivery.objects.filter(
        message=message, state=State.PENDING, batchable=True, in_chunk=False
    )
    for row in waiting.filter(expires_at__lte=now):
        row.message = message
        mailer._transition(
            row,
            State.EXPIRED,
            reason="expired before any provider accepted it",
            next_due_at=None,
            batchable=False,
        )
    sample_row = waiting.order_by("pk").first()
    if sample_row is None:
        return "empty", 0
    verdict, reason, due = mailer.can_send(mailer._check_for(sample_row, message, chunk=True))
    if verdict == "pause":
        MailingRecord.objects.filter(pk=record.pk).update(next_due_at=due)
        return "stop", 0
    if verdict == "block":
        _block(mailer, message, list(waiting), reason, route)
        return "stop", 0
    attachments = mailer._load_attachments(message)
    sample = _build(mailer, message, [sample_row], {}, attachments)
    if not sample:
        return "ok", 0

    provider, states = None, breaker.load()
    for name in mailer._ordered_names(route, record.preferred_provider):
        candidate = get_provider(name)
        sample[0][1].options = route.options.get(name) or {}
        if candidate.supports(sample[0][1]):
            continue
        if not breaker.allow(name, states):
            continue
        provider = candidate
        break
    if provider is None:
        # Every provider is cut or unable: look again in a while.
        MailingRecord.objects.filter(pk=record.pk).update(
            next_due_at=now + timedelta(seconds=_NO_PROVIDER_WAIT)
        )
        return "stop", 0
    name = provider.name
    options = route.options.get(name) or {}
    if not provider.batch_limit or provider.batch_supports(sample[0][1]):
        # No native batch for this variant here: it goes one by one instead.
        waiting.update(batchable=False, preferred_provider=name, updated_at=now)
        return "stop", 0

    ids = list(waiting.order_by("pk").values_list("pk", flat=True)[: provider.batch_limit])
    chunk = MailingChunk.objects.create(
        mailing=record,
        message=message,
        provider=name,
        claimed_at=now,
        created_at=now,
        updated_at=now,
    )
    # Atomic claim: only rows still waiting become part of this chunk.
    Delivery.objects.filter(
        pk__in=ids, state=State.PENDING, batchable=True, in_chunk=False
    ).update(
        state=State.SENDING,
        chunk=chunk,
        in_chunk=True,
        claimed_at=now,
        provider=name,
        attempts_count=F("attempts_count") + 1,
        updated_at=now,
    )
    rows = list(Delivery.objects.filter(chunk=chunk, in_chunk=True).order_by("pk"))

    # Checked before every send: an address may have bounced meanwhile.
    blocked = suppression.suppressed_among([row.recipient for row in rows])
    keep = []
    for row in rows:
        if suppression.normalize(row.recipient) in blocked:
            row.message = message
            Delivery.objects.filter(pk=row.pk).update(in_chunk=False, batchable=False)
            mailer._transition(
                row,
                State.SUPPRESSED,
                reason="address on the suppression list",
                next_due_at=None,
            )
        else:
            keep.append(row)
    built = _build(mailer, message, keep, options, attachments)

    if provider.batch_max_bytes:
        # A request has a size limit too: what does not fit waits for the next.
        size, fits = 0, []
        for index, (row, outgoing) in enumerate(built):
            size += outgoing.approximate_size()
            if fits and size > provider.batch_max_bytes:
                _release(
                    [r for r, _ in built[index:]], batchable=True, reason="", due=now
                )
                break
            fits.append((row, outgoing))
        built = fits
    if not built:
        chunk.delete()
        return "ok", 0

    rows = [row for row, _ in built]
    MailingChunk.objects.filter(pk=chunk.pk).update(size=len(rows))
    result, started, duration = _request(provider, built, chunk, pace)
    outcome = _apply(mailer, chunk, message, rows, result, route, started, duration)
    return outcome, 1


def _request(provider, built, chunk, pace):
    """One batch request; a provider bug becomes a classified result."""
    _pause(provider, pace)
    started = clock.now()
    begin = time.monotonic()
    try:
        result = provider.send_batch(
            [outgoing for _, outgoing in built],
            str(chunk.uid),
            conf.seconds(conf.get("ATTEMPT_TIMEOUT")),
        )
    except Exception as exc:  # a provider bug must not kill the sweep
        logger.exception("narada: batch through %s raised", provider.name)
        result = results.BatchResult(
            results.PROVIDER_ERROR, error_type=type(exc).__name__, error_detail=str(exc)
        )
    duration = int((time.monotonic() - begin) * 1000)
    MailingChunk.objects.filter(pk=chunk.pk).update(
        requests=F("requests") + 1, duration_ms=duration, updated_at=clock.now()
    )
    return result, started, duration


def _log_attempts(rows, items, name, route, started, duration):
    """One attempt row per delivery, as the one-by-one path writes them."""
    attempts = []
    errors = 0
    for row, item in zip(rows, items):
        failed = item.result != results.ACCEPTED
        errors += failed
        attempts.append(
            Attempt(
                delivery=row,
                number=row.attempts_count,
                provider=name,
                result=item.result,
                status_code=item.status_code,
                error_type=item.error_type[:200],
                error_detail=item.error_detail,
                # The whole answer of a batch is kept once, on the chunk.
                response_raw=item.raw if failed and len(items) != 1 else None,
                provider_message_id=item.message_id[:255],
                duration_ms=duration,
                started_at=started,
            )
        )
    Attempt.objects.bulk_create(attempts, batch_size=_SLICE)
    stats.bump(name, route.name, attempts=len(attempts), attempt_errors=errors)


def _error(result):
    return {
        "result": result.result,
        "status_code": result.status_code,
        "type": result.error_type,
        "detail": result.error_detail,
        "response": result.raw,
    }


def _close(chunk, state, **fields):
    MailingChunk.objects.filter(pk=chunk.pk).update(
        state=state, updated_at=clock.now(), **fields
    )
    chunk.state = state


def _apply(mailer, chunk, message, rows, result, route, started, duration, replay=False):
    """Settle a chunk from its answer: 'ok', 'stop' or 'unknown' (replays only)."""
    name = chunk.provider
    now = clock.now()
    if result.result == results.ACCEPTED:
        _log_attempts(rows, result.items, name, route, started, duration)
        _apply_items(mailer, chunk, message, rows, result.items, route)
        return "ok"

    whole = results.AttemptResult(
        result.result,
        status_code=result.status_code,
        error_type=result.error_type,
        error_detail=result.error_detail,
    )
    _log_attempts(rows, [whole] * len(rows), name, route, started, duration)
    error = _error(result)

    if result.result == results.DOUBTFUL or (
        replay and result.result in (results.PROVIDER_ERROR, results.ACCOUNT_ERROR)
    ):
        if replay:
            # Still unknown whether the first request was accepted.
            MailingChunk.objects.filter(pk=chunk.pk).update(error=error)
            return "unknown"
        delays = _verify_delays(route)
        due = now + timedelta(seconds=delays[0])
        provider = get_provider(name)
        fields = {
            "state": State.DOUBTFUL,
            "state_reason": result.error_detail,
            "verify_step": 0,
            "updated_at": now,
        }
        if provider.batch_replay_safe:
            # The chunk asks again with its key; its deliveries wait for it.
            fields["next_due_at"] = None
            _close(chunk, ChunkState.DOUBTFUL, next_due_at=due, verify_step=0, error=error)
        else:
            # No safe replay: each delivery is verified on its own.
            fields.update(next_due_at=due, in_chunk=False, batchable=False)
            _close(chunk, ChunkState.RELEASED, error=error)
        for ids in _slices([row.pk for row in rows]):
            Delivery.objects.filter(pk__in=ids, in_chunk=True).update(**fields)
        stats.bump(name, route.name, doubtful=len(rows))
        for row in rows:
            previous, row.state = row.state, State.DOUBTFUL
            mailer._notify(row, message, State.DOUBTFUL, previous, result.error_detail)
        return "stop"

    if result.result in (results.PROVIDER_ERROR, results.ACCOUNT_ERROR):
        due = now
        if result.status_code == 429:
            # A rate limit is not a broken provider: wait, do not cut it.
            wait = result.retry_after or conf.seconds(conf.get("MAILING_RATE_LIMIT_WAIT"))
            due = now + timedelta(seconds=wait)
            MailingRecord.objects.filter(pk=chunk.mailing_id).update(next_due_at=due)
        else:
            account = result.result == results.ACCOUNT_ERROR
            until = breaker.record_failure(name, result.error_detail, account=account)
            if account:
                mailer._alert(
                    "provider_account_error",
                    provider=name,
                    detail=result.error_detail,
                    status_code=result.status_code,
                )
            if until is not None:
                logger.error("narada: provider %s cut until %s", name, until)
                mailer._alert(
                    "provider_cut", provider=name, until=until, reason=result.error_detail
                )
        # The chunk was not accepted: its deliveries wait for another one.
        _release(rows, batchable=True, reason=result.error_detail, due=due)
        _close(chunk, ChunkState.FAILED, error=error)
        return "stop"

    # The request itself was refused: sending one by one tells which message is wrong.
    _release(rows, batchable=False, reason=result.error_detail, due=now, preferred=name)
    _close(chunk, ChunkState.RELEASED, error=error)
    return "ok"


def _apply_items(mailer, chunk, message, rows, items, route):
    """The provider answered message by message."""
    name = chunk.provider
    now = clock.now()
    keep_values = conf.seconds(route.setting("RETENTION")["BODY_ON_SUCCESS"]) != 0
    accepted, others = [], []
    for row, item in zip(rows, items):
        row.message = message
        (accepted if item.result == results.ACCEPTED else others).append((row, item))

    previous = {}
    with transaction.atomic():
        for row, item in accepted:
            previous[row.pk] = row.state
            row.state = State.SENT
            row.state_reason = ""
            row.provider = name
            row.provider_message_id = item.message_id[:255]
            row.sent_at = now
            row.next_due_at = None
            row.in_chunk = False
            row.batchable = False
            row.updated_at = now
        Delivery.objects.bulk_update(
            [row for row, _ in accepted],
            [
                "state", "state_reason", "provider", "provider_message_id", "sent_at",
                "next_due_at", "in_chunk", "batchable", "updated_at",
            ],
            batch_size=100,
        )
        if not keep_values:
            for ids in _slices([row.pk for row, _ in accepted]):
                Delivery.objects.filter(pk__in=ids).update(variables=None)
        stats.bump(name, route.name, sent=len(accepted))
        _close(chunk, ChunkState.DONE, accepted=len(accepted), next_due_at=None)
    for row, _ in accepted:
        mailer._notify(row, message, State.SENT, previous[row.pk], "")
    if accepted and breaker.record_success(name, breaker.load()):
        mailer._alert("provider_recovered", provider=name)

    account_reported = False
    for ids in _slices([row.pk for row, _ in others]):
        Delivery.objects.filter(pk__in=ids).update(in_chunk=False, batchable=False)
    for row, item in others:
        error = mailer._error_dict(name, item)
        if item.result == results.MESSAGE_ERROR:
            mailer._transition(
                row, State.FAILED, reason=item.error_detail, provider=name,
                next_due_at=None, error=error,
            )
        elif item.result == results.RECIPIENT_REJECTED:
            # One provider refusing the address blocks it for all of them.
            suppression.suppress(
                row.recipient,
                reason=suppression.Reason.REJECTED,
                source=name,
                note=item.error_detail,
                detail={"correlation_id": str(row.correlation_id)},
            )
            mailer._transition(
                row,
                State.SUPPRESSED,
                reason=item.error_detail or "recipient rejected by the provider",
                provider=name,
                next_due_at=None,
                error=error,
            )
        else:
            if item.result == results.ACCOUNT_ERROR and not account_reported:
                account_reported = True
                breaker.record_failure(name, item.error_detail, account=True)
                mailer._alert(
                    "provider_account_error", provider=name, detail=item.error_detail,
                    status_code=item.status_code,
                )
            # Not taken by this provider: one by one, through the next one.
            mailer._transition(
                row, State.PENDING, reason=item.error_detail, tried_providers=[name],
                next_due_at=now, error=error,
            )
    if accepted:
        retention.finalize_message(message.pk)


def _resolve_chunks(mailer, now, pace):
    """Chunks left mid-request by a crash, and doubtful ones due for a replay."""
    used = 0
    limit = now - timedelta(seconds=conf.seconds(conf.get("STALE_SENDING_AFTER")))
    stale = MailingChunk.objects.filter(state=ChunkState.SENDING, claimed_at__lte=limit)
    for chunk in stale.select_related("message"):
        claimed = MailingChunk.objects.filter(
            pk=chunk.pk, state=ChunkState.SENDING, claimed_at=chunk.claimed_at
        ).update(claimed_at=now)
        if not claimed:
            continue
        rows = list(Delivery.objects.filter(chunk=chunk, in_chunk=True).order_by("pk"))
        route = conf.get_route(chunk.message.route, fallback=True)
        lost = results.BatchResult(
            results.DOUBTFUL, error_detail="the sending process stopped mid-request"
        )
        _apply(mailer, chunk, chunk.message, rows, lost, route, now, 0)

    lease = now + timedelta(seconds=conf.seconds(conf.get("ATTEMPT_TIMEOUT")) + 30)
    due = MailingChunk.objects.filter(state=ChunkState.DOUBTFUL, next_due_at__lte=now)
    for chunk in due.select_related("message"):
        # Claim by pushing the due time forward: only one process replays.
        claimed = MailingChunk.objects.filter(
            pk=chunk.pk, state=ChunkState.DOUBTFUL, next_due_at__lte=now
        ).update(next_due_at=lease, claimed_at=now)
        if claimed:
            used += _replay(mailer, chunk, now, pace)
    return used


def _replay(mailer, chunk, now, pace):
    """Repeat a doubtful chunk with its key: returns the requests made."""
    message = chunk.message
    name = chunk.provider
    route = conf.get_route(message.route, fallback=True)
    rows = list(Delivery.objects.filter(chunk=chunk, in_chunk=True).order_by("pk"))
    if not rows:
        _close(chunk, ChunkState.DONE, next_due_at=None)
        return 0
    for row in rows:
        row.message = message
    if rows[0].expires_at <= now:
        mailer._alert("doubtful_unresolved", provider=name, chunk=str(chunk.uid))
        Delivery.objects.filter(chunk=chunk, in_chunk=True).update(in_chunk=False)
        for row in rows:
            mailer._transition(
                row,
                State.EXPIRED,
                reason="expired without knowing whether the provider accepted it",
                next_due_at=None,
            )
        _close(chunk, ChunkState.FAILED, next_due_at=None)
        return 0

    verdict, reason, due = mailer.can_send(mailer._check_for(rows[0], message, chunk=True))
    if verdict == "pause":
        MailingChunk.objects.filter(pk=chunk.pk).update(next_due_at=due)
        return 0
    if verdict == "block":
        reason = f"{reason} (unconfirmed: {name} may have accepted it)"
        _block(mailer, message, rows, reason, route)
        _close(chunk, ChunkState.FAILED, next_due_at=None)
        return 0

    provider = get_provider(name)
    options = route.options.get(name) or {}
    # Built from what is stored: the request must match the first one exactly.
    built = _build(mailer, message, rows, options, mailer._load_attachments(message))
    rows = [row for row, _ in built]
    Delivery.objects.filter(pk__in=[r.pk for r in rows]).update(
        attempts_count=F("attempts_count") + 1
    )
    for row in rows:
        row.attempts_count += 1
    result, started, duration = _request(provider, built, chunk, pace)
    outcome = _apply(
        mailer, chunk, message, rows, result, route, started, duration, replay=True
    )
    if outcome != "unknown":
        if result.result == results.ACCEPTED:
            mailer._alert("doubtful_resolved", provider=name, chunk=str(chunk.uid))
        return 1

    delays = _verify_delays(route)
    step = chunk.verify_step
    if step + 1 < len(delays):
        wait = max(delays[step + 1] - delays[step], 0)
        MailingChunk.objects.filter(pk=chunk.pk).update(
            verify_step=step + 1, next_due_at=now + timedelta(seconds=wait)
        )
    elif route.setting("ON_UNVERIFIABLE") == "resend":
        # Nothing answers: send one by one elsewhere, accepting a duplicate.
        mailer._alert(
            "doubtful_unresolved", provider=name, chunk=str(chunk.uid), action="resend"
        )
        _release(
            rows,
            batchable=False,
            reason="batch not confirmed; sending through another provider",
            due=now,
            tried=[name],
        )
        _close(chunk, ChunkState.RELEASED, next_due_at=None)
    else:
        # Keep asking until the deliveries expire.
        MailingChunk.objects.filter(pk=chunk.pk).update(
            next_due_at=now + timedelta(seconds=delays[-1] or 60)
        )
    return 1
