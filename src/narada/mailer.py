"""NaradaMultiMailer: the single entry point for sending and for the sweep."""

import logging
import random
import time
import uuid
from dataclasses import dataclass, field
from datetime import timedelta

from django.conf import settings
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.db import IntegrityError, transaction
from django.db.models import F, Q

from . import breaker, clock, conf, events, heartbeat, render, retention, stats, suppression
from .envelope import Attachment, Envelope
from .hooks import Allow, Block, Pause, Rewrite, SendCheck
from .models import Attempt, Delivery, Message
from .providers import get_provider
from .providers import base as results
from .providers.base import Outgoing
from .signals import delivery_state_changed
from . import mailing

logger = logging.getLogger("narada")

State = Delivery.State

# Counter of the daily statistics that each final or notable state feeds.
_STATE_COUNTER = {
    State.SENT: "sent",
    State.DOUBTFUL: "doubtful",
    State.FAILED: "failed",
    State.BLOCKED: "blocked",
    State.SUPPRESSED: "suppressed",
    State.EXPIRED: "expired",
}

# States the application's error callback is told about.
_ERROR_EVENTS = {
    State.FAILED: "delivery_failed",
    State.EXPIRED: "delivery_expired",
    State.SUPPRESSED: "recipient_rejected",
}


@dataclass
class DeliveryResult:
    recipient: str
    state: str
    correlation_id: str
    reason: str = ""
    provider: str = ""
    provider_message_id: str = ""
    kind: str = "to"


@dataclass
class SendResult:
    message_id: str
    deliveries: list = field(default_factory=list)
    # True when the dedupe key matched a message that already existed.
    duplicate: bool = False

    @property
    def states(self):
        return {d.recipient: d.state for d in self.deliveries}

    @property
    def ok(self):
        """True when every delivery was accepted by a provider."""
        return bool(self.deliveries) and all(
            d.state == State.SENT for d in self.deliveries
        )

    @property
    def problems(self):
        """Deliveries that will never be sent: failed, blocked, suppressed, expired."""
        final_bad = (State.FAILED, State.BLOCKED, State.SUPPRESSED, State.EXPIRED)
        return [d for d in self.deliveries if d.state in final_bad]


def _result_for(message):
    rows = message.deliveries.order_by("pk")
    return SendResult(
        message_id=str(message.uid),
        deliveries=[
            DeliveryResult(
                recipient=row.recipient,
                state=row.state,
                correlation_id=str(row.correlation_id),
                reason=row.state_reason,
                provider=row.provider,
                provider_message_id=row.provider_message_id,
                kind=row.kind,
            )
            for row in rows
        ],
    )


def _call_safely(func, *args, **kwargs):
    """Run application code without letting it break a send."""
    try:
        return func(*args, **kwargs)
    except Exception:
        logger.exception("narada: application callback failed")
        return None


class NaradaMultiMailer:
    """Routes, failover, breaker and the database log, with or without a queue."""

    # ------------------------------------------------------------------ send

    def send(self, envelope, sync=None):
        """Record the envelope and, in sync mode, try to send it right away."""
        message, created = self._record(envelope)
        if not created:
            result = _result_for(message)
            result.duplicate = True
            return result
        if sync is None:
            sync = conf.get("DEFAULT_SYNC")
        if sync:
            budget = envelope.sync_budget
            if budget is None:
                budget = conf.seconds(conf.get("SYNC_BUDGET"))
            self._send_now(message, time.monotonic() + budget)
        else:
            self._wake()
        result = _result_for(message)
        self._warn_if_sweep_is_stale(result)
        return result

    def send_many(self, envelopes, sync=False):
        """Record many envelopes; one provider is chosen for the whole batch."""
        preferred = {}
        created_messages = []
        output = []
        for envelope in envelopes:
            route = conf.get_route(envelope.route)
            if route.name not in preferred:
                order = self._ordered_names(route)
                preferred[route.name] = order[0] if order else ""
            message, created = self._record(envelope, preferred[route.name])
            output.append((message, created))
            if created:
                created_messages.append(message)
        if sync:
            deadline = time.monotonic() + conf.seconds(conf.get("SYNC_BUDGET"))
            for message in created_messages:
                self._send_now(message, deadline)
        elif created_messages:
            self._wake()
        final = []
        for message, created in output:
            result = _result_for(message)
            result.duplicate = not created
            final.append(result)
        return final

    def _send_now(self, message, deadline):
        timeout = conf.seconds(conf.get("SYNC_ATTEMPT_TIMEOUT"))
        pending = message.deliveries.filter(state=State.PENDING).order_by("pk")
        for delivery_id in pending.values_list("pk", flat=True):
            if time.monotonic() >= deadline:
                break
            self.process(delivery_id, deadline=deadline, attempt_timeout=timeout)

    def _wake(self):
        queue = conf.load_callable(conf.get("QUEUE"))
        if queue is not None:
            _call_safely(queue().wake)

    def _warn_if_sweep_is_stale(self, result):
        """Safety net: work was left for a sweep that does not seem to run."""
        waiting = [d for d in result.deliveries if d.state in Delivery.LIVE_STATES]
        if not waiting:
            return
        status = heartbeat.status()
        if status["stale"] and status["last_run_at"] is None:
            # A sweep that never ran gets the same margin from the oldest wait.
            oldest = (
                Delivery.objects.filter(state__in=Delivery.LIVE_STATES)
                .order_by("created_at")
                .values_list("created_at", flat=True)
                .first()
            )
            waited = (clock.now() - oldest).total_seconds() if oldest else 0
            if waited <= status["max_age"]:
                return
        if status["stale"]:
            logger.warning(
                "narada: deliveries are waiting but process_due has not run "
                "recently (last run: %s)",
                status["last_run_at"],
            )
            self._alert("sweep_stale", last_run_at=status["last_run_at"])

    # ---------------------------------------------------------------- record

    def _record(self, envelope, preferred_provider=""):
        """Create the message and its deliveries; returns (message, created)."""
        envelope.validate()
        route = conf.get_route(envelope.route)
        if envelope.dedupe_key:
            existing = Message.objects.filter(dedupe_key=envelope.dedupe_key).first()
            if existing is not None:
                return existing, False

        block_reason = None
        hook = conf.load_callable(conf.get("PRE_SEND"))
        if hook is not None:
            decision = hook(envelope)
            if isinstance(decision, Block):
                block_reason = decision.reason or "blocked by the pre-send hook"
            elif isinstance(decision, Rewrite):
                if decision.to is not None:
                    envelope.to = list(decision.to)
                if decision.cc is not None:
                    envelope.cc = list(decision.cc)
                if decision.bcc is not None:
                    envelope.bcc = list(decision.bcc)
                if not envelope.to:
                    block_reason = "the pre-send hook left no recipients"
            elif decision is not None and not isinstance(decision, Allow):
                raise TypeError("PRE_SEND must return Allow, Block, Rewrite or None")

        # One list for every provider, checked for recipients and for copies.
        everyone = [*envelope.to, *envelope.cc, *envelope.bcc]
        suppressed = suppression.suppressed_among(everyone)
        dropped = [
            a for a in [*envelope.cc, *envelope.bcc] if suppression.normalize(a) in suppressed
        ]

        def allowed(addresses):
            return [a for a in addresses if suppression.normalize(a) not in suppressed]

        now = clock.now()
        track_copies = envelope.track_copies
        if track_copies is None:
            track_copies = route.setting("TRACK_COPIES")
        expires_after = envelope.expires_after
        if expires_after is None:
            expires_after = conf.seconds(route.setting("EXPIRES_AFTER"))
        expires_at = now + timedelta(seconds=expires_after)
        # A tracked bcc becomes its own delivery instead of a hidden copy.
        tracked_bcc = allowed(envelope.bcc) if track_copies else []
        plain_bcc = [] if track_copies else allowed(envelope.bcc)

        try:
            with transaction.atomic():
                message = Message.objects.create(
                    route=route.name,
                    sender=envelope.sender or settings.DEFAULT_FROM_EMAIL,
                    subject=envelope.subject,
                    cc=allowed(envelope.cc),
                    bcc=plain_bcc,
                    dropped_copies=dropped,
                    reply_to=list(envelope.reply_to),
                    headers=dict(envelope.headers),
                    tags=list(envelope.tags),
                    metadata=dict(envelope.metadata),
                    priority=envelope.priority,
                    urgent=envelope.urgent,
                    dedupe_key=envelope.dedupe_key or None,
                    reference=envelope.reference,
                    body={"text": envelope.text, "html": envelope.html},
                    created_at=now,
                )
                rows = []
                recipients = [(a, Delivery.Kind.TO) for a in envelope.to]
                recipients += [(a, Delivery.Kind.BCC) for a in tracked_bcc]
                carrier_chosen = False
                for address, kind in recipients:
                    if block_reason:
                        state, reason = State.BLOCKED, block_reason
                    elif suppression.normalize(address) in suppressed:
                        state, reason = State.SUPPRESSED, "address on the suppression list"
                    else:
                        state, reason = State.PENDING, ""
                    # The untracked copies travel with the first delivery that is sent.
                    carries = state == State.PENDING and not carrier_chosen
                    carrier_chosen = carrier_chosen or carries
                    rows.append(
                        Delivery(
                            message=message,
                            recipient=address,
                            kind=kind,
                            carries_copies=carries,
                            state=state,
                            state_reason=reason,
                            preferred_provider=preferred_provider,
                            next_due_at=now if state == State.PENDING else None,
                            expires_at=expires_at,
                            created_at=now,
                            updated_at=now,
                        )
                    )
                Delivery.objects.bulk_create(rows)
        except IntegrityError:
            # Another process created the same dedupe key at the same time.
            existing = Message.objects.filter(dedupe_key=envelope.dedupe_key).first()
            if existing is None:
                raise
            return existing, False

        stopped = [row for row in rows if row.state != State.PENDING]
        for row in stopped:
            stats.bump("", route.name, **{_STATE_COUNTER[row.state]: 1})
            self._notify(row, message, row.state, "", row.state_reason)
        if len(stopped) < len(rows) and envelope.attachments:
            self._store_attachments(message, envelope.attachments)
        if stopped:
            retention.finalize_message(message.pk)
        return message, True

    @staticmethod
    def _safe_attachment_name(filename):
        # The display name may be anything; the stored path must stay in its folder.
        name = str(filename).replace("\\", "/").rsplit("/", 1)[-1].strip()
        return name if name not in ("", ".", "..") else "attachment"

    def _store_attachments(self, message, attachments):
        stored = []
        for index, attachment in enumerate(attachments):
            path = default_storage.save(
                f"narada/{message.uid}/{index}-{self._safe_attachment_name(attachment.filename)}",
                ContentFile(attachment.content),
            )
            stored.append(
                {
                    "filename": attachment.filename,
                    "path": path,
                    "mimetype": attachment.mimetype,
                    "content_id": attachment.content_id,
                    "size": len(attachment.content),
                }
            )
        message.attachments = stored
        Message.objects.filter(pk=message.pk).update(attachments=stored)

    # --------------------------------------------------------------- process

    def process(self, delivery_id, deadline=None, attempt_timeout=None):
        """Try one pending delivery; returns its state, or None if not claimed."""
        now = clock.now()
        claimed = Delivery.objects.filter(pk=delivery_id, state=State.PENDING).update(
            state=State.SENDING, claimed_at=now, updated_at=now
        )
        if not claimed:
            return None
        delivery = Delivery.objects.select_related("message").get(pk=delivery_id)
        if attempt_timeout is None:
            attempt_timeout = conf.seconds(conf.get("ATTEMPT_TIMEOUT"))
        return self._run(delivery, deadline, attempt_timeout)

    def _run(self, delivery, deadline, attempt_timeout):
        """Walk the route for a claimed delivery until something settles it."""
        message = delivery.message
        route = conf.get_route(message.route, fallback=True)
        if delivery.expires_at <= clock.now():
            return self._expire(delivery)
        # Checked before every send: the address may have bounced meanwhile.
        if suppression.is_suppressed(delivery.recipient):
            return self._transition(
                delivery,
                State.SUPPRESSED,
                reason="address on the suppression list",
                next_due_at=None,
            )

        verdict, reason, due = self.can_send(self._check_for(delivery, message))
        if verdict == "block":
            return self._transition(delivery, State.BLOCKED, reason=reason, next_due_at=None)
        if verdict == "pause":
            return self._back_to_pending(
                delivery, list(delivery.tried_providers), reason, due=due
            )

        tried = list(delivery.tried_providers)
        failed_over = bool(tried)
        outgoing = None
        unsupported = {}
        states = breaker.load()

        for name in self._ordered_names(route, delivery.preferred_provider):
            if name in tried:
                continue
            provider = get_provider(name)
            if outgoing is None:
                outgoing = self._outgoing(delivery, message)
            outgoing.options = route.options.get(name) or {}
            # Capability filter: do not spend an attempt on a certain error.
            reason = provider.supports(outgoing)
            if reason:
                unsupported[name] = reason
                continue
            if not breaker.allow(name, states):
                continue
            timeout = attempt_timeout
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return self._back_to_pending(delivery, tried, "sync budget used up")
                timeout = min(timeout, remaining)

            attempt = self._attempt(delivery, provider, outgoing, timeout, route)
            if attempt.result == results.ACCEPTED:
                if breaker.record_success(name, states):
                    self._alert("provider_recovered", provider=name)
                if failed_over:
                    stats.bump(name, route.name, failovers=1)
                    self._alert(
                        "failover_used",
                        provider=name,
                        skipped=list(tried),
                        correlation_id=str(delivery.correlation_id),
                    )
                return self._transition(
                    delivery,
                    State.SENT,
                    provider=name,
                    provider_message_id=attempt.message_id[:255],
                    sent_at=clock.now(),
                    next_due_at=None,
                    tried_providers=tried,
                )
            if attempt.result == results.DOUBTFUL:
                delays = self._verify_delays(message)
                return self._transition(
                    delivery,
                    State.DOUBTFUL,
                    reason=attempt.error_detail,
                    provider=name,
                    verify_step=0,
                    next_due_at=clock.now() + timedelta(seconds=delays[0]),
                    tried_providers=tried,
                    error=self._error_dict(name, attempt),
                )
            if attempt.result == results.MESSAGE_ERROR:
                return self._transition(
                    delivery,
                    State.FAILED,
                    reason=attempt.error_detail,
                    provider=name,
                    next_due_at=None,
                    error=self._error_dict(name, attempt),
                )
            if attempt.result == results.RECIPIENT_REJECTED:
                # One provider refusing the address blocks it for all of them.
                suppression.suppress(
                    delivery.recipient,
                    reason=suppression.Reason.REJECTED,
                    source=name,
                    note=attempt.error_detail,
                    detail={"correlation_id": str(delivery.correlation_id)},
                )
                return self._transition(
                    delivery,
                    State.SUPPRESSED,
                    reason=attempt.error_detail or "recipient rejected by the provider",
                    provider=name,
                    next_due_at=None,
                    error=self._error_dict(name, attempt),
                )
            # The provider did not take it: remember that and try the next one.
            tried.append(name)
            failed_over = True
            delivery.error = self._error_dict(name, attempt)
            if attempt.result == results.UNSUPPORTED:
                unsupported[name] = attempt.error_detail
                continue
            account = attempt.result == results.ACCOUNT_ERROR
            until = breaker.record_failure(name, attempt.error_detail, account=account)
            if account:
                self._alert(
                    "provider_account_error",
                    provider=name,
                    detail=attempt.error_detail,
                    status_code=attempt.status_code,
                )
            if until is not None:
                logger.error("narada: provider %s cut until %s", name, until)
                self._alert(
                    "provider_cut", provider=name, until=until, reason=attempt.error_detail
                )
                states = breaker.load()

        if unsupported and len(unsupported) == len(route.providers):
            # No provider of the route can ever send this message.
            return self._transition(
                delivery,
                State.FAILED,
                reason="no provider of the route can send this message",
                next_due_at=None,
                error={"unsupported": unsupported},
            )
        return self._schedule_retry(delivery, route)

    @staticmethod
    def _check_for(delivery, message, chunk=False):
        record = message.mailing if message.mailing_id else None
        return SendCheck(
            route=message.route,
            recipient="" if chunk else delivery.recipient,
            reference="" if chunk else (delivery.reference or message.reference),
            tags=tuple(message.tags),
            metadata=dict(message.metadata),
            urgent=message.urgent,
            message_id=str(message.uid),
            mailing_id=str(record.uid) if record else "",
            mailing_reference=record.reference if record else "",
            variant=message.variant,
        )

    def can_send(self, check):
        """Ask CAN_SEND: ('allow' | 'block' | 'pause', reason, next try)."""
        hook = conf.load_callable(conf.get("CAN_SEND"))
        if hook is None:
            return "allow", "", None
        wait = conf.seconds(conf.get("CAN_SEND_PAUSE"))
        try:
            decision = hook(check)
            if decision is not None and not isinstance(decision, (Allow, Block, Pause)):
                raise TypeError("CAN_SEND must return Allow, Block, Pause or None")
        except Exception as exc:
            # A brake that cannot answer holds the send; it never lets it through.
            logger.exception("narada: CAN_SEND failed")
            self._alert(
                "can_send_failed", error=f"{type(exc).__name__}: {exc}", route=check.route
            )
            decision = Pause("CAN_SEND failed; held until it answers")
        if isinstance(decision, Block):
            return "block", decision.reason or "blocked by CAN_SEND", None
        if isinstance(decision, Pause):
            if decision.retry_after is not None:
                wait = decision.retry_after
            reason = decision.reason or "paused by CAN_SEND"
            return "pause", reason, clock.now() + timedelta(seconds=wait)
        return "allow", "", None

    def _attempt(self, delivery, provider, outgoing, timeout, route):
        """Call the provider once and write the attempt down."""
        number = delivery.attempts_count + 1
        started = clock.now()
        # Saved first so a crash mid-send leaves a trace of who was being tried.
        Delivery.objects.filter(pk=delivery.pk).update(
            provider=provider.name, attempts_count=number, updated_at=started
        )
        delivery.provider = provider.name
        delivery.attempts_count = number
        begin = time.monotonic()
        try:
            result = provider.send(outgoing, timeout)
        except Exception as exc:  # a provider bug must not kill the sweep
            logger.exception("narada: provider %s raised", provider.name)
            result = results.AttemptResult(
                results.PROVIDER_ERROR,
                error_type=type(exc).__name__,
                error_detail=str(exc),
            )
        duration = int((time.monotonic() - begin) * 1000)
        self._record_attempt(delivery, provider.name, result, number, started, duration, route)
        return result

    @staticmethod
    def _record_attempt(delivery, provider_name, result, number, started, duration, route):
        Attempt.objects.create(
            delivery=delivery,
            number=number,
            provider=provider_name,
            result=result.result,
            status_code=result.status_code,
            error_type=result.error_type[:200],
            error_detail=result.error_detail,
            response_raw=result.raw,
            provider_message_id=result.message_id[:255],
            duration_ms=duration,
            started_at=started,
        )
        failed = result.result != results.ACCEPTED
        stats.bump(provider_name, route.name, attempts=1, attempt_errors=int(failed))

    @staticmethod
    def _error_dict(provider_name, attempt):
        return {
            "provider": provider_name,
            "result": attempt.result,
            "status_code": attempt.status_code,
            "type": attempt.error_type,
            "detail": attempt.error_detail,
            "response": attempt.raw,
        }

    @staticmethod
    def _load_attachments(message):
        attachments = []
        for item in message.attachments or []:
            with default_storage.open(item["path"]) as handle:
                content = handle.read()
            attachments.append(
                Attachment(
                    filename=item["filename"],
                    content=content,
                    mimetype=item["mimetype"],
                    content_id=item.get("content_id"),
                )
            )
        return attachments

    def _outgoing(self, delivery, message, attachments=None):
        body = message.body or {}
        if attachments is None:
            attachments = self._load_attachments(message)
        copies = delivery.carries_copies
        subject, text, html = message.subject, body.get("text", ""), body.get("html", "")
        headers = dict(message.headers)
        if message.is_template:
            # A mailing variant: this recipient's values go in now.
            values = delivery.variables or {}
            subject = render.render_header(subject, values)
            text = render.render(text, values)
            html = render.render(html, values, html=True)
            headers = {k: render.render_header(v, values) for k, v in headers.items()}
        return Outgoing(
            correlation_id=str(delivery.correlation_id),
            sender=message.sender,
            to=delivery.recipient,
            subject=subject,
            text=text,
            html=html,
            cc=list(message.cc) if copies else [],
            bcc=list(message.bcc) if copies else [],
            reply_to=list(message.reply_to),
            attachments=attachments,
            headers=headers,
            tags=list(message.tags),
            metadata=dict(message.metadata),
            idempotency_key=str(delivery.correlation_id),
        )

    def _ordered_names(self, route, preferred=""):
        """Providers of the route in the order its policy wants them tried."""
        names = list(route.providers)
        if route.policy == "cheapest_available":
            costs = conf.providers_config()

            def cost_key(item):
                index, name = item
                cost = costs.get(name, {}).get("cost_per_1000")
                # Unknown cost goes last, in declared order.
                return (cost is None, cost if cost is not None else 0, index)

            names = [name for _, name in sorted(enumerate(names), key=cost_key)]
        elif route.policy == "weighted":
            pool = list(names)
            names = []
            while pool:
                weights = [max(float(route.weights.get(n, 1)), 0.0) for n in pool]
                if not any(weights):
                    names.extend(pool)
                    break
                choice = random.choices(pool, weights=weights, k=1)[0]
                names.append(choice)
                pool.remove(choice)
        if preferred and preferred in names:
            names.remove(preferred)
            names.insert(0, preferred)
        return names

    @staticmethod
    def _verify_delays(message):
        key = "URGENT_VERIFY_DELAYS" if message.urgent else "VERIFY_DELAYS"
        route = conf.get_route(message.route, fallback=True)
        return [conf.seconds(v) for v in route.setting(key)] or [0]

    # ----------------------------------------------------------- transitions

    def _transition(self, delivery, new_state, reason="", **fields):
        """Move a claimed delivery to a new state, with stats and notification."""
        previous = delivery.state
        now = clock.now()
        if new_state == State.SENT and delivery.variables is not None:
            # A recipient's values are body: gone on success unless kept on purpose.
            route = conf.get_route(delivery.message.route, fallback=True)
            if conf.seconds(route.setting("RETENTION")["BODY_ON_SUCCESS"]) == 0:
                fields["variables"] = None
        with transaction.atomic():
            updated = Delivery.objects.filter(pk=delivery.pk, state=previous).update(
                state=new_state, state_reason=reason, updated_at=now, **fields
            )
            if not updated:
                return None
            counter = _STATE_COUNTER.get(new_state)
            if counter:
                provider = fields.get("provider", delivery.provider)
                stats.bump(provider, delivery.message.route, **{counter: 1})
        delivery.state = new_state
        delivery.state_reason = reason
        for name, value in fields.items():
            setattr(delivery, name, value)
        self._notify(delivery, delivery.message, new_state, previous, reason)
        if new_state not in Delivery.LIVE_STATES:
            retention.finalize_message(delivery.message_id)
        return new_state

    def _back_to_pending(self, delivery, tried, reason, due=None):
        return self._transition(
            delivery,
            State.PENDING,
            reason=reason,
            tried_providers=tried,
            next_due_at=due or clock.now(),
        )

    def _schedule_retry(self, delivery, route):
        """Every provider failed or is cut: wait and walk the route again."""
        cycle = delivery.route_cycle + 1
        delays = [conf.seconds(v) for v in route.setting("RETRY_DELAYS")] or [60]
        delay = delays[min(cycle - 1, len(delays) - 1)]
        due = min(clock.now() + timedelta(seconds=delay), delivery.expires_at)
        return self._transition(
            delivery,
            State.PENDING,
            reason="no provider accepted the message; will retry",
            tried_providers=[],
            route_cycle=cycle,
            next_due_at=due,
            error=delivery.error,
        )

    def _expire(self, delivery):
        return self._transition(
            delivery,
            State.EXPIRED,
            reason="expired before any provider accepted it",
            next_due_at=None,
        )

    def _notify(self, delivery, message, state, previous, reason):
        """Tell the application after commit; its failures never break a send."""
        payload = {
            "correlation_id": str(delivery.correlation_id),
            "state": str(state),
            "previous_state": str(previous),
            "provider": delivery.provider,
            "reason": reason,
            "recipient": delivery.recipient,
            "message_id": str(message.uid),
            "reference": delivery.reference or message.reference,
        }

        def emit():
            delivery_state_changed.send_robust(sender=Delivery, **payload)
            callback = conf.load_callable(conf.get("ON_STATE_CHANGE"))
            if callback is not None:
                _call_safely(callback, **payload)
            event = _ERROR_EVENTS.get(state)
            if event:
                self._alert(event, **payload)

        transaction.on_commit(emit)

    def _alert(self, event, **details):
        """Named event for the notifiers and, if it is a problem, for ON_ERROR."""
        events.emit(event, **details)

    # ----------------------------------------------------------------- sweep

    def process_due(self, limit=None):
        """Do everything that is due: pending, retries, doubtful, expiries, purge."""
        begin = time.monotonic()
        now = clock.now()
        limit = limit or conf.get("BATCH_SIZE")
        summary = {
            "processed": 0, "sent": 0, "recovered": 0, "synced": 0, "purged": None,
            "chunks": 0,
        }

        summary["recovered"] = self._recover_stale(now)
        summary["chunks"] = mailing.run_due(self, now)
        # What a chunk handed to the one-by-one path is due from this moment.
        now = clock.now()

        due = (
            Delivery.objects.filter(state__in=(State.PENDING, State.DOUBTFUL))
            # Mailing deliveries waiting for a batch belong to the chunk sweep.
            .filter(batchable=False, in_chunk=False)
            .filter(Q(next_due_at__lte=now) | Q(expires_at__lte=now))
            .order_by("-message__priority", "next_due_at")
            .values_list("pk", "state")[:limit]
        )
        for delivery_id, state in list(due):
            if state == State.PENDING:
                outcome = self.process(delivery_id)
            else:
                outcome = self._resolve_doubtful(delivery_id)
            if outcome is not None:
                summary["processed"] += 1
                if outcome == State.SENT:
                    summary["sent"] += 1

        summary["synced"] = suppression.run_due_syncs()
        self._check_bounce_rates(now)

        purged = False
        row = heartbeat.Heartbeat.objects.filter(name=heartbeat.NAME).first()
        every = conf.seconds(conf.get("PURGE_EVERY"))
        last = row.last_purge_at if row else None
        if last is None or (now - last).total_seconds() >= every:
            summary["purged"] = retention.purge()
            purged = True
        duration = int((time.monotonic() - begin) * 1000)
        heartbeat.record(duration, summary["processed"], purged=purged)
        return summary

    def _check_bounce_rates(self, now):
        """Report, once a day per provider, a bounce rate above the threshold."""
        from datetime import timezone as dt_timezone

        from django.db.models import Sum

        from .models import DailyStat, ProviderState

        rule = conf.get("BOUNCE_RATE")
        if rule["THRESHOLD"] is None:
            return
        day = now.astimezone(dt_timezone.utc).date()
        totals = (
            DailyStat.objects.filter(day=day)
            .exclude(provider="")
            .values("provider")
            .annotate(sent_total=Sum("sent"), bounced_total=Sum("bounced"))
        )
        for row in totals:
            sent, bounced = row["sent_total"] or 0, row["bounced_total"] or 0
            if sent < rule["MIN_SENT"] or bounced / sent <= rule["THRESHOLD"]:
                continue
            ProviderState.objects.get_or_create(
                name=row["provider"], defaults={"updated_at": now}
            )
            # Conditional update: only one process reports it, once per day.
            first = (
                ProviderState.objects.filter(name=row["provider"])
                .exclude(bounce_alert_day=day)
                .update(bounce_alert_day=day)
            )
            if first:
                self._alert(
                    "bounce_rate_high",
                    provider=row["provider"],
                    sent=sent,
                    bounced=bounced,
                    rate=round(bounced / sent, 4),
                )

    def _recover_stale(self, now):
        """A delivery left in 'sending' by a crashed process is not lost."""
        limit = now - timedelta(seconds=conf.seconds(conf.get("STALE_SENDING_AFTER")))
        stale = Delivery.objects.filter(
            state=State.SENDING, claimed_at__lte=limit, in_chunk=False
        )
        recovered = 0
        for delivery in stale.select_related("message"):
            if delivery.provider:
                # An attempt had started: we cannot know if it was accepted.
                ok = self._transition(
                    delivery,
                    State.DOUBTFUL,
                    reason="the sending process stopped mid-attempt",
                    verify_step=0,
                    next_due_at=now,
                )
            else:
                ok = self._back_to_pending(
                    delivery, list(delivery.tried_providers), "recovered", due=now
                )
            recovered += bool(ok)
        return recovered

    def _resolve_doubtful(self, delivery_id):
        """Ask the provider whether it has the message before sending elsewhere."""
        now = clock.now()
        # Claim by pushing the due time forward: only one process verifies.
        lease = now + timedelta(seconds=conf.seconds(conf.get("ATTEMPT_TIMEOUT")) + 30)
        claimed = (
            Delivery.objects.filter(pk=delivery_id, state=State.DOUBTFUL)
            .filter(Q(next_due_at__lte=now) | Q(expires_at__lte=now))
            .update(next_due_at=lease, claimed_at=now)
        )
        if not claimed:
            return None
        delivery = Delivery.objects.select_related("message").get(pk=delivery_id)
        message = delivery.message
        route = conf.get_route(message.route, fallback=True)

        if delivery.expires_at > now:
            # Verifying can mean sending again, so the brake applies here too.
            verdict, reason, due = self.can_send(self._check_for(delivery, message))
            if verdict == "block":
                reason = f"{reason} (unconfirmed: {delivery.provider} may have accepted it)"
                return self._transition(delivery, State.BLOCKED, reason=reason, next_due_at=None)
            if verdict == "pause":
                Delivery.objects.filter(pk=delivery.pk, state=State.DOUBTFUL).update(
                    next_due_at=due, updated_at=now
                )
                return State.DOUBTFUL

        options = route.options.get(delivery.provider) or {}

        def build_outgoing():
            outgoing = self._outgoing(delivery, message)
            outgoing.options = options
            return outgoing

        started = clock.now()
        begin = time.monotonic()
        verdict = results.VerifyResult(None)
        try:
            verdict = results.VerifyResult.coerce(
                get_provider(delivery.provider).verify(
                    delivery,
                    options=options,
                    build_outgoing=build_outgoing,
                    timeout=conf.seconds(conf.get("ATTEMPT_TIMEOUT")),
                )
            )
        except Exception:
            logger.exception("narada: verification with %s failed", delivery.provider)
        if verdict.attempt is not None:
            # Verifying meant sending again with the same key: log that attempt.
            number = delivery.attempts_count + 1
            Delivery.objects.filter(pk=delivery.pk).update(attempts_count=number)
            delivery.attempts_count = number
            duration = int((time.monotonic() - begin) * 1000)
            self._record_attempt(
                delivery, delivery.provider, verdict.attempt, number, started, duration, route
            )
        answer = verdict.found
        if answer is True:
            self._alert(
                "doubtful_resolved",
                correlation_id=str(delivery.correlation_id),
                provider=delivery.provider,
            )
            fields = {"sent_at": clock.now(), "next_due_at": None}
            if verdict.message_id:
                fields["provider_message_id"] = verdict.message_id[:255]
            return self._transition(delivery, State.SENT, **fields)
        if delivery.expires_at <= now:
            self._alert(
                "doubtful_unresolved",
                correlation_id=str(delivery.correlation_id),
                provider=delivery.provider,
            )
            return self._expire(delivery)

        delays = self._verify_delays(message)
        step = delivery.verify_step
        if step + 1 < len(delays):
            # Not found may only mean not indexed yet: ask again later.
            wait = max(delays[step + 1] - delays[step], 0)
            Delivery.objects.filter(pk=delivery.pk, state=State.DOUBTFUL).update(
                verify_step=F("verify_step") + 1,
                next_due_at=now + timedelta(seconds=wait),
                updated_at=now,
            )
            return State.DOUBTFUL

        if answer is None and route.setting("ON_UNVERIFIABLE") != "resend":
            # Keep waiting; the expiry will close it.
            Delivery.objects.filter(pk=delivery.pk, state=State.DOUBTFUL).update(
                next_due_at=delivery.expires_at, updated_at=now
            )
            return State.DOUBTFUL

        if answer is None:
            self._alert(
                "doubtful_unresolved",
                correlation_id=str(delivery.correlation_id),
                provider=delivery.provider,
                action="resend",
            )
        tried = list(delivery.tried_providers)
        if delivery.provider and delivery.provider not in tried:
            tried.append(delivery.provider)
        reason = "not found at the provider; sending through another one"
        self._back_to_pending(delivery, tried, reason, due=now)
        return self.process(delivery.pk) or State.PENDING


# ------------------------------------------------------------ public helpers


def send(envelope, sync=None):
    return NaradaMultiMailer().send(envelope, sync=sync)


def send_many(envelopes, sync=False):
    return NaradaMultiMailer().send_many(envelopes, sync=sync)


def send_mailing(spec):
    return mailing.send_mailing(NaradaMultiMailer(), spec)


def process_due(limit=None):
    return NaradaMultiMailer().process_due(limit=limit)


def get_delivery(correlation_id):
    """Look one delivery up by Narada's correlation id; None if unknown."""
    try:
        correlation_id = uuid.UUID(str(correlation_id))
    except ValueError:
        return None
    return (
        Delivery.objects.select_related("message")
        .filter(correlation_id=correlation_id)
        .first()
    )


def changed_since(moment):
    """Deliveries whose state changed at or after a moment, oldest first."""
    return (
        Delivery.objects.select_related("message")
        .filter(updated_at__gte=moment)
        .order_by("updated_at", "pk")
    )


__all__ = [
    "NaradaMultiMailer",
    "SendResult",
    "DeliveryResult",
    "Envelope",
    "send",
    "send_many",
    "process_due",
    "get_delivery",
    "changed_since",
]
