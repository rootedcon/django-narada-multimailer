from django.dispatch import Signal

# Sent after commit on every delivery state change.
# kwargs: correlation_id, state, previous_state, provider, reason, recipient,
# message_id, reference.
delivery_state_changed = Signal()

# Sent when a provider webhook reports something about a delivery.
# kwargs: correlation_id, event_type, reject_reason, outcome, provider,
# recipient, message_id, reference, occurred_at.
delivery_event_received = Signal()

# Sent when an address enters or leaves the suppression list.
# kwargs: email, action ("added" or "removed"), reason, source, actor.
suppression_changed = Signal()
