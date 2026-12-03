# Changes

## 0.1.0a1 (unreleased)

First pre-release. Not yet tested against live provider accounts.

- Security: attachment file names are sanitized before being stored, so a
  caller-supplied `../../name` can no longer escape the storage folder.
- `Envelope`, `send()`, `send_many()` and `process_due()`, with or without a queue.
- Mailings: `send_mailing()` with variants and per-recipient `{{variables}}`, sent
  in native batches on Postmark and Resend, one provider per mailing.
- `CAN_SEND` hook asked before every attempt and chunk: allow, block or pause.
- Routes with `priority`, `weighted` and `cheapest_available` policies.
- Failover, capability filter and a database-backed provider circuit breaker.
- Delivery log (`Message`, `Delivery`, `Attempt`) with atomic claims and a dedupe key.
- Verification of doubtful sends for Postmark, Resend (idempotency key) and SendGrid.
- Single suppression list, checked before every send, with provider sync on removal
  and an import command.
- Delivery events from anymail webhooks (`outcome` plus the raw payload).
- Named events, notifiers (logging, email), `ON_ERROR` and state-change signals.
- Configurable retention per kind of data and per route; anonymous daily counters.
- Optional Django admin and optional RQ / Celery queue adapters.
- Commands: `narada_process`, `narada_check`, `narada_import_suppressions`.
