# Provider capabilities (confirmed)

Researched on **2026-12-02** against the official documentation of each provider and the
source of django-anymail 15.3. Nothing here was tested against a live account.

Legend: **C** = confirmed in official docs (link given) · **I** = inferred, not stated by the
provider · **?** = not found / must be measured.

Reliability of the reading:

- Resend: raw `.md` docs pages and the OpenAPI spec, read directly.
- SendGrid: the official OpenAPI repo (`twilio/sendgrid-oai`) read directly; twilio.com and
  support pages through a summarising fetcher.
- Postmark: all pages through a summarising fetcher.
- anymail: source, docs and changelog of tag `v15.3`.

Numbers that came through a summarising fetcher must be re-checked against the linked page
before they become load-bearing in code.

---

## 1. Summary

| Capability | Postmark | Resend | SendGrid |
|---|---|---|---|
| Native batch | `/email/batch`: 500 messages, 50 MB, per-message result (C) | `/emails/batch`: 100 emails, no attachments, all-or-nothing by default (C) | `personalizations`: 1000 per request, 1000 recipients total, one 202 for all (C; all-or-nothing is I) |
| Max message size | 10 MB incl. attachments (C) | 40 MB after Base64 (C) | 30 MB (C) |
| Max recipients per message | 50, To+Cc+Bcc combined (C) | `to` max 50; cc/bcc limit (?) | 1000 per request (C) |
| Idempotency | None, stated by Postmark (C) | `Idempotency-Key`, 24 h, 1–256 chars, single and batch (C) | None found (?); `batch_id` is not idempotency (C) |
| Find a message by our id | Outbound search by ONE `metadata_*` field (C) | No filter of any kind; replay the idempotency key instead (C) | Email Logs by category (C); custom args only in the paid Activity Feed (C) |
| Where the correlation id goes | `Metadata` | Idempotency key + tag | Category + custom arg |
| Indexing delay | Not documented (?) | Not documented (?) | "Near real-time", no figure (?) |
| Lookup retention | 45 days default, 7–365 configurable (C) | 30 days, all plans (C) | 30 days in Email Logs (C) |
| Suppression API: read | Yes, per stream (C) | Yes, per team (C) | Yes, six separate lists (C) |
| Suppression API: add | Yes, 50 per call (C) | Yes, 100 per call (C) | Only global/group unsubscribes (C) |
| Suppression API: remove | Yes, except spam complaints (C) | Yes (C) | Yes, per list (C) |
| Suppression change webhook | `SubscriptionChange` (C) | `suppression.added` / `.removed` (C) | Only via delivery events (C) |
| Send to a suppressed address | Synchronous error 406 (C) | 200 + later `email.suppressed` (C) | 202 + later `dropped` (C) |
| Traffic separation | Message streams, separate IP ranges (C) | Subdomains only (C) | IP pools and subusers, Pro plan and above (C) |
| Webhook authentication | Basic auth or custom header; no signature (C) | Svix signature (C) | ECDSA signature, optional OAuth (C) |
| Published API rate limit | None; 429 exists (C) | 10 req/s per team (C) | 10,000 req/s on mail send (C) |
| anymail support | Full (C) | Full (C) | Full again since 15.3 (C) |

---

## 2. Postmark

Sources: [Email API](https://postmarkapp.com/developer/api/email-api) ·
[API overview and error codes](https://postmarkapp.com/developer/api/overview) ·
[Messages API](https://postmarkapp.com/developer/api/messages-api) ·
[Suppressions API](https://postmarkapp.com/developer/api/suppressions-api) ·
[Bounce API](https://postmarkapp.com/developer/api/bounce-api) ·
[Message Streams API](https://postmarkapp.com/developer/api/message-streams-api) ·
[Bulk API](https://postmarkapp.com/developer/api/bulk-email) ·
[Webhooks overview](https://postmarkapp.com/developer/webhooks/webhooks-overview) ·
[Metadata FAQ](https://postmarkapp.com/support/article/1125-custom-metadata-faq) ·
[Idempotency article](https://postmarkapp.com/support/article/what-is-an-idempotency-key) ·
[Size limits](https://postmarkapp.com/support/article/1056-what-are-the-attachment-and-email-size-limits) ·
[Pricing](https://postmarkapp.com/pricing.txt)

### Batch
- `POST /email/batch`: up to 500 messages and 50 MB per call. More than 500 rejects the whole
  call (ErrorCode 410).
- The response is an array with one result per message, in request order. The call returns
  HTTP 200 even when individual messages fail, so partial success is normal.
- `POST /email/batchWithTemplates` behaves the same.
- `POST /email/bulk` is a newer, asynchronous API for broadcasts. It needs approval from
  Postmark support, validates all-or-nothing, and reports aggregate status only (no
  per-message `MessageID`), which makes verification harder than with `/email/batch`.

### Idempotency
- Not supported: "At this time, Postmark does not currently support an idempotency key
  feature."

### Verification lookup
- `GET /messages/outbound` filters by `recipient`, `fromemail`, `tag`, `status`, `subject`,
  `fromdate`/`todate`, `messagestream` and one `metadata_<name>` field per query.
- Custom headers are not searchable: the correlation id must go in `Metadata`.
- `messagestream` defaults to `outbound`. A lookup that omits the stream silently misses
  messages sent on any other stream.
- `count` max 500; `count + offset` cannot exceed 10,000.
- Dates are interpreted in US Eastern Time, not UTC.
- Metadata limits: 10 fields, names up to 20 characters, values up to 80 characters.
- Indexing delay is not documented. The search backend was replaced on 2026-11-03/04 and a
  "Delays in activity data" incident followed on 2026-11-05
  ([status history](https://status.postmarkapp.com/history)).

### Suppressions
- Per message stream: `GET /message-streams/{stream}/suppressions/dump`,
  `POST .../suppressions`, `POST .../suppressions/delete`.
- 50 addresses per create or delete call, with a per-item result.
- Reasons: `HardBounce`, `SpamComplaint`, `ManualSuppression`. Origins: `Recipient`,
  `Customer`, `Admin`.
- `SpamComplaint` suppressions cannot be deleted through the API.
- Dump filters: reason, origin, date range, email address. Pagination is undocumented (?).

### Traffic separation
- Stream types: `Transactional`, `Broadcasts`, `Inbound`. Up to 10 streams per server.
- Selected per message with `MessageStream`; defaults to `outbound`.
- Transactional and broadcast traffic use separate IP ranges.
- The default broadcast stream id is inconsistent in Postmark's own pages (`broadcast` vs
  `broadcasts`): read it from `GET /message-streams`, never hardcode it.

### Errors
- Provider-side, not accepted: HTTP 500 (ErrorCode 101), HTTP 503 (ErrorCode 100,
  maintenance), HTTP 429.
- Account or configuration (another provider would work; alert): 401/ErrorCode 10 (bad
  token), 412, 413 (account not approved), 1235/1236 (stream), unconfirmed sender signature.
- Recipient or content: 300 (invalid address or missing body), 402, 403, 406 (inactive
  recipient), 411, HTTP 413 (too large).
- ErrorCode 406 means the address is on Postmark's suppression list for that stream. It is
  input for the unified suppression list, not a reason to fail over.
- In a batch these codes arrive per item inside an HTTP 200.

### Webhooks
- Events: Delivery, Bounce, SpamComplaint, Open, Click, SubscriptionChange.
- Payloads include `MessageID`, `Metadata`, `Tag` and `MessageStream`.
- `SubscriptionChange` fires on hard bounce, spam complaint, unsubscribe, manual suppression
  and reactivation: it is the inbound channel for suppression sync.
- No signature. Basic auth or custom headers only. Configured per stream.
- Retries: 6, at 1, 5, 10, 10, 10 and 15 minutes; only on 5xx, 408, 429 and network errors.

### Limits and pricing
- No numeric API rate limit is published. Postmark recommends at most 10 concurrent
  connections per IP.
- Monthly list prices (Basic plan): 10k $15 · 50k $55 · 125k $115 · 300k $245. Broadcast is
  billed the same as transactional. Inbound counts toward volume.

---

## 3. Resend

Sources: [Send batch](https://resend.com/docs/api-reference/emails/send-batch-emails) ·
[Send email](https://resend.com/docs/api-reference/emails/send-email) ·
[Idempotency keys](https://resend.com/docs/dashboard/emails/idempotency-keys) ·
[List emails](https://resend.com/docs/api-reference/emails/list-emails) ·
[Retrieve email](https://resend.com/docs/api-reference/emails/retrieve-email) ·
[Errors](https://resend.com/docs/api-reference/errors) ·
[Rate limit](https://resend.com/docs/api-reference/rate-limit) ·
[Suppressions](https://resend.com/docs/dashboard/emails/email-suppressions) ·
[List suppressions](https://resend.com/docs/api-reference/suppressions/list-suppressions) ·
[Suppression API changelog](https://resend.com/changelog/suppression-list-support) ·
[Webhook event types](https://resend.com/docs/webhooks/event-types) ·
[Webhook retries](https://resend.com/docs/webhooks/retries-and-replays) ·
[Tags](https://resend.com/docs/dashboard/emails/tags) ·
[Quotas and limits](https://resend.com/docs/knowledge-base/account-quotas-and-limits) ·
[Pricing](https://resend.com/docs/knowledge-base/what-is-resend-pricing) ·
[OpenAPI spec](https://raw.githubusercontent.com/resend/resend-openapi/main/resend.yaml)

### Batch
- `POST /emails/batch`: up to 100 emails per call.
- `attachments` is not supported in batch, which also rules out inline images. `tags` and
  `scheduled_at` are supported.
- All-or-nothing by default. A permissive mode exists (header
  `x-batch-validation: permissive`, response gains `errors: [{index, message}]`), but it is
  documented only in the [CLI docs](https://resend.com/docs/cli) and the Node SDK source,
  not in the API reference.
- Response ids are positionally aligned with the request.

### Idempotency
- `Idempotency-Key` header on single send and batch. Kept for 24 hours. 1–256 characters.
- Same key with a different body: `409 invalid_idempotent_request`.
- Same key while the first request is still running: `409 concurrent_idempotent_requests`
  (safe to retry later).
- A replay returns the original response, including the email id (by the docs' wording; not
  tested).
- Whether failed responses are also cached and replayed is not documented (?).

### Verification lookup
- `GET /emails` accepts only `limit`, `after` and `before`. There is no filter by tag,
  recipient, date or idempotency key, and list items carry no tags.
- `GET /emails/{id}` returns tags but needs Resend's id, which is unknown after a timeout.
- The only clean verification is to replay the identical request with the same
  `Idempotency-Key`: 200 means it was accepted; `concurrent_idempotent_requests` means wait;
  if the first request never arrived, the replay sends without duplicating.
- The request body must be byte-identical on replay.
- Fallback: the `email.sent` webhook carries `email_id` and `tags`.
- Indexing delay is not documented.

### Suppressions
- Public API since 2026-07-28: `GET /suppressions`, `GET /suppressions/{id-or-email}`,
  `POST /suppressions`, `DELETE /suppressions/{id-or-email}`,
  `POST /suppressions/batch/add` and `/batch/remove` (1–100 per call).
- The list is per team: it applies across all domains and subdomains.
- Fields: `id`, `email`, `origin` (`bounce`, `complaint`, `manual`), `source_id`,
  `created_at`. There is no reason, note or author field.
- The list endpoint filters only by `origin`. Point lookup by email is available.
- Sending to a suppressed address is not an API error: the call returns 200 with an id, then
  the email gets status `suppressed` and an `email.suppressed` webhook.
- Webhooks `suppression.added` and `suppression.removed` exist for syncing.
- Not all mailbox providers report complaints (Gmail notably does not).
- Contacts and topics (Broadcasts product) are separate: an unsubscribed contact still
  receives `/emails` sends unless the request carries a `topic_id`.

### Traffic separation
- No streams. Resend recommends separate subdomains, each verified on its own.
- Dedicated IP pools: add-on on the Scale plan, above 3,000 emails per day.
- Subdomains do not isolate suppressions, since the list is team-wide.

### Errors
- 400/422: validation and field errors (`validation_error`, `invalid_parameter`,
  `missing_required_field`, `invalid_attachment`).
- 401/403: key or domain problems (`missing_api_key`, `restricted_api_key`,
  `suspended_api_key`, `from` domain not verified). `validation_error` is reused for some
  of these, so classify by status and message, not by name alone.
- 429: `rate_limit_exceeded`, `daily_quota_exceeded` (Free only), `monthly_quota_exceeded`.
  On a quota 429 Resend does not queue or retry.
- 500 `application_error`; 503 `service_unavailable`.
- Rate limit: 10 requests per second per team. Headers `ratelimit-limit`,
  `ratelimit-remaining`, `ratelimit-reset`, `retry-after`.
- Requests without a `User-Agent` may get a 403.

### Webhooks
- Email events: `sent`, `delivered`, `delivery_delayed`, `bounced`, `complained`, `opened`,
  `clicked`, `failed`, `suppressed`, `scheduled`.
- Payload includes `email_id`, `to[]`, `subject` and `tags`. Custom headers are not in the
  documented payload.
- Signed with Svix. Retries keep the same `svix-id`, so dedupe on it.
- Retry schedule: immediately, 5 s, 5 min, 30 min, 2 h, 5 h, 10 h, 10 h.

### Tags, limits and pricing
- Up to 75 tags per email; name and value are ASCII letters, digits, `_` and `-`, max 256
  characters. A UUID fits.
- Retention: 30 days on all non-Enterprise plans.
- Monthly list prices: 50k $20 (Pro) · 100k $35 (Pro) · 200k $160 (Scale) · 500k $350
  (Scale). Overage is off by default; without it sending stops with a 429.

---

## 4. SendGrid

Sources: [Mail send](https://www.twilio.com/docs/sendgrid/api-reference/mail-send/mail-send) ·
[Mail send limitations](https://www.twilio.com/docs/sendgrid/api-reference/mail-send/limitations) ·
[Personalizations](https://www.twilio.com/docs/sendgrid/for-developers/sending-email/personalizations) ·
[X-Message-ID](https://www.twilio.com/docs/sendgrid/glossary/x-message-id) ·
[Email Logs API](https://www.twilio.com/docs/sendgrid/api-reference/email-logs) ·
[Email Activity API](https://www.twilio.com/docs/sendgrid/for-developers/sending-email/getting-started-email-activity-api) ·
[Activity rate limit change](https://www.twilio.com/en-us/changelog/rate-limit-change-for-the-twilio-sendgrid-email-activity-api) ·
[Suppressions overview](https://www.twilio.com/docs/sendgrid/ui/sending-email/index-suppressions) ·
[Blocks](https://www.twilio.com/docs/sendgrid/ui/sending-email/blocks) ·
[IP pools](https://www.twilio.com/docs/sendgrid/ui/account-and-settings/ip-pools) ·
[Event Webhook](https://www.twilio.com/docs/sendgrid/for-developers/tracking-events/event) ·
[Webhook security](https://www.twilio.com/docs/sendgrid/for-developers/tracking-events/getting-started-event-webhook-security-features) ·
[4xx errors](https://support.sendgrid.com/hc/en-us/articles/18322114821403-4XX-API-Errors-and-Troubleshooting-Suggestions) ·
[Categories](https://www.twilio.com/docs/sendgrid/for-developers/sending-email/categories) ·
[Pricing](https://www.twilio.com/en-us/products/email-api/pricing) ·
[OpenAPI repo](https://github.com/twilio/sendgrid-oai)

### Batch
- `POST /v3/mail/send`: up to 1000 personalizations and 1000 recipients (to+cc+bcc) per
  request. Each address may appear only once across personalizations.
- Email size under 30 MB. Custom args under 10,000 bytes in total.
- The only success response is one 202 for the whole request, with an `X-Message-ID` header
  and no body. Request-level all-or-nothing is inferred, not stated.
- `X-Message-ID` identifies the request; each recipient's `sg_message_id` starts with it.

### Idempotency
- None found in the reference, the spec or the FAQ.
- `batch_id` only groups scheduled sends for pause or cancel.

### Verification lookup
- **Email Logs API** (`POST /v3/logs`, `GET /v3/logs/{sg_message_id}`), launched 2025-11-04:
  included for all customers, 30 days of history. Filters: `to_email`, `from_email`,
  `subject`, `status`, `event`, `categories`, `sg_message_id`, creation time. Custom args
  are returned per message but are **not** a filter. Rate limit unpublished.
- **Email Activity Feed API** (`GET /v3/messages`): paid add-on. Filters include
  `unique_args['key']="value"` and `msg_id LIKE '<X-Message-ID>%'`. Limited to 6 requests
  per minute since 2025-12-09. No pagination; `limit` max 1000.
- Without the add-on, the correlation id is only searchable as a **category**. Categories
  are capped at 10 per message, 255 characters, US-ASCII, and SendGrid recommends about 100
  unique categories in total (1,000 daily on paid plans, for stats). Whether a
  one-category-per-message scheme degrades Logs search is unknown (?).
- Indexing delay: "near real-time", no figure. A 404 is ambiguous between "does not exist",
  "not indexed yet" and "past retention".

### Suppressions
- Six separate lists: bounces, blocks, spam reports, invalid emails, global unsubscribes,
  group unsubscribes. Each has list, get-one and delete endpoints, with time filters and
  pagination (page size up to 500) on the first five.
- Only global and group unsubscribes can be **added** by API. A bounce or complaint learned
  from another provider can only be pushed into SendGrid as a global unsubscribe.
- No single endpoint checks one address across all lists.
- A **block** is not a suppression: it relates to the sender IP or the content and the
  address is not kept on a list. In webhooks it arrives as `event: bounce` with
  `type: "blocked"`. The unified list must not suppress on it.

### Traffic separation
- `ip_pool_name` per send; needs dedicated IPs, available on Pro and Premier (one included
  from Pro 100k). Essentials has no dedicated IP.
- Subusers (Pro and above, up to 15) have separate reputation, stats and authenticated
  domains.
- Categories are for analytics only.

### Errors
- Documented for mail send: 202, 400, 401, 403, 404, 405, 413, 500. 429 is documented
  generically.
- 400 and 413: payload problems.
- 401 also covers "Maximum credits exceeded" (hard cap at 10x plan volume on Essentials and
  Pro since 2026-06-25), "Account Disabled" and IP not allowed. 403 also covers "temporarily
  blocked from sending emails due to repeated bad requests" and unverified sender identity.
  These are provider-level faults, not content errors.
- Recipient problems are asynchronous: a 202 followed by `dropped` is a suppression hit.
- Rate limit: 10,000 requests per second on mail send.

### Webhooks
- Events: `processed`, `dropped`, `deferred`, `delivered`, `bounce`, `open`, `click`,
  `spamreport`, `unsubscribe`, `group_unsubscribe`, `group_resubscribe`.
- Custom args are merged into the top level of each event, so keys can collide with system
  fields: namespace them.
- ECDSA signature (headers `X-Twilio-Email-Event-Webhook-Signature` and `-Timestamp`);
  OAuth 2.0 is also available.
- Retries for up to 24 hours. Duplicates are possible: dedupe on `sg_event_id`.

### Pricing
- The free plan was retired in 2025; new accounts get a 60-day trial at 100 emails per day.
- Monthly list prices: Essentials 50k $19.95 · Essentials 100k $34.95 · Pro 100k $89.95 ·
  Pro 300k $249.
- The price of the Email Activity add-on is not published (?).

---

## 5. django-anymail 15.3

Source: tag `v15.3` of [anymail/django-anymail](https://github.com/anymail/django-anymail)
(released 2026-11-24): code, `docs/` and `CHANGELOG.rst`. Rendered docs:
[anymail.dev](https://anymail.dev/).

- Requires Python 3.10+ and Django 5.0+. BSD-3-Clause.
- SendGrid lost official support in 13.0.1 (2025-07) and regained it in 15.3.
- Several providers in one process: `get_connection("anymail.backends.<esp>.EmailBackend",
  **kwargs)`. Settings resolve from kwargs first, so credentials can come from a callable.
  Two instances of the same backend with different keys can coexist.
- Anymail 15.1+ also understands Django 6.1's `MAILERS` setting.
- `metadata` is sent as Postmark `Metadata`, SendGrid `custom_args`, and for Resend as an
  `X-Metadata` **email header**, visible to the recipient.
- `tags`: Postmark allows one; SendGrid maps them to categories; Resend gets an `X-Tags`
  header (native Resend tags need `esp_extra`).
- Errors: every non-2xx raises `AnymailRequestsAPIError` with `status_code`. Network errors
  and timeouts are wrapped in the same class with `status_code=None` and still pass
  `isinstance(e, requests.ReadTimeout)` and similar. Anymail never retries.
- Postmark: ErrorCodes 300 and 406 become recipient statuses `invalid` and `rejected`
  (`AnymailRecipientsRefused` when all recipients fail) instead of an API error.
- Send-time status: Postmark reports `sent`/`rejected`/`invalid`; Resend and SendGrid always
  report `queued`.
- `REQUESTS_TIMEOUT` defaults to 30 s; accepts a `(connect, read)` tuple, per instance.
- No support for HTTP request headers per message, so Resend's `Idempotency-Key` needs a
  backend or payload subclass.
- Batch: triggered by `merge_data`/`merge_metadata`/`merge_headers`. Anymail does not chunk
  or enforce provider batch limits.
- Signals: `pre_send` (can cancel with `AnymailCancelSend`) and `post_send`. `post_send`
  does not fire when the send raises an API error.
- Webhooks: one URL per provider; the basic-auth `WEBHOOK_SECRET` is shared by all
  providers. Resend (Svix) and SendGrid (ECDSA) signatures are supported.
- Resend tracking events: `recipient` is always the first `to`, so one recipient per message
  is needed to attribute bounces.
- Nothing for suppression lists, message lookup or provider status.
- `fail_silently` is deprecated.

---

## 6. To measure or verify before relying on it

1. Indexing delay of each lookup API (Postmark outbound search, SendGrid Email Logs), under
   normal load. No provider publishes a figure.
2. Resend: that a replay with the same `Idempotency-Key` returns the original id, and what
   happens when the first response was an error.
3. Resend: that anymail's Resend backend produces a byte-identical body on a second build of
   the same message.
4. Resend: whether webhook payloads really include custom headers. Anymail reads
   `X-Metadata` from `data.headers`; Resend's documented payload shows no headers.
5. SendGrid: whether one unique category per message is workable for Email Logs lookup.
6. Postmark: pagination of the suppression dump, and the real id of the default broadcast
   stream.
7. Resend: cc/bcc limits on `/emails`, and behaviour when adding an already-suppressed
   address.
8. Re-read the Postmark and twilio.com figures on the raw pages (see the reliability note at
   the top).
9. Batches as Narada sends them (`narada/providers/batch_api.py`): Resend's batch answer is
   assumed to be `{"data": [{"id": ...}]}` in request order, and a replayed batch with the
   same `Idempotency-Key` is assumed to return it again; Postmark's per-item `ErrorCode`
   values other than 0, 406 and the account codes are treated as a wrong message.
