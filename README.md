# django-narada-multimailer

Send email through **several providers at once** from Django, on top of
[django-anymail](https://anymail.dev/): routes per kind of mail, failover when a
provider does not accept a message, a circuit breaker for providers that are
down, verification before a doubtful send is repeated elsewhere, one suppression
list for all providers, and a delivery log in your own database.

It needs **no message queue**. Everything works with a database and a command
you run every minute; a queue is only an optional way to react sooner.

> **Pre-release (0.1.0a1).** The test suite simulates the providers' HTTP
> responses. The code has not yet been exercised against live Postmark, Resend
> or SendGrid accounts. Do not put production mail through it yet.

Named after Nārada, the messenger sage who travels between worlds carrying news.

## Why

Providers differ a lot in price, and any of them can fail. Narada lets you keep
several and decide, per kind of mail, which one goes first:

- **cost**: bulk mail through the cheapest provider;
- **resilience**: if one fails, the mail leaves through another;
- **reputation**: transactional and bulk traffic kept apart.

## Install

```bash
pip install django-narada-multimailer
```

```python
INSTALLED_APPS = [..., "anymail", "narada"]
```

```bash
python manage.py migrate
```

Requires Python 3.10+, Django 5.0+ and django-anymail 15.3+.

## Quick start

With no configuration at all, Narada sends through the email backend Django
already uses, and adds the log, the retries and the suppression list:

```python
from narada import Envelope, send

result = send(Envelope(to=["ana@example.com"], subject="Welcome", text="Hello"))
result.ok          # True when every recipient was accepted by a provider
result.states      # {"ana@example.com": "sent"}
result.problems    # deliveries that will never be sent, with the reason
```

Then run the sweep every 30–60 seconds, from cron, a scheduler or a loop:

```bash
python manage.py narada_process              # one pass
python manage.py narada_process --loop 30    # keep running
```

The sweep sends what is pending, retries, verifies doubtful sends, expires old
ones and applies retention. Nothing else needs to run.

## Several providers

```python
NARADA = {
    "PROVIDERS": {
        "postmark": {"backend": "postmark", "cost_per_1000": 1.10},
        "resend":   {"backend": "resend",   "cost_per_1000": 0.40},
    },
    "ROUTES": {
        "transactional": {"providers": ["postmark", "resend"], "policy": "priority"},
        "bulk": {
            "providers": ["resend", "postmark"],
            "policy": "cheapest_available",
            "options": {"postmark": {"esp_extra": {"MessageStream": "broadcast"}}},
        },
    },
}
```

```python
send(Envelope(to=[...], subject=..., html=..., route="bulk"))
```

- `backend` is `postmark`, `resend`, `sendgrid`, `smtp`, `django` (your
  `EMAIL_BACKEND`) or the dotted path of any Django email backend. Use `class`
  instead to plug your own `narada.providers.Provider`.
- Policies: `priority` (declared order), `cheapest_available` (lowest
  `cost_per_1000` you declared; Narada does not look prices up) and `weighted`
  (`"weights": {"postmark": 3, "resend": 1}`).
- `options` are per route and provider: `esp_extra` (stream, IP pool…),
  `connection` (backend keyword arguments) and `from_email`.
- An envelope without a route uses `DEFAULT_ROUTE` (`"default"`, which is made of
  every declared provider if you do not define it). Naming a route that does not
  exist is an error.
- `send_many(envelopes)` picks the provider once for the whole batch; only the
  messages that fail move to another one.

### Credentials

Anymail's own settings work (`ANYMAIL = {"POSTMARK_SERVER_TOKEN": ...}`). To keep
credentials elsewhere, for example encrypted in your database:

```python
NARADA = {"CREDENTIALS": "myapp.mail.credentials"}

def credentials(provider_name, provider_config):
    return {"api_key": load_secret(provider_name)}   # backend keyword arguments
```

Narada's own provider calls (verification, suppression sync, native batches)
use the same credentials and the anymail `api_url` option. That URL is not
validated: an `http://` endpoint would be used as configured, so only point it
at addresses you trust.

## Mailings: bulk sends with variables

A mailing is one bulk send: a few **variants** (typically one per language) and
many **recipients**, each with its own values. You render your layout once per
variant, not once per person, and Narada sends native batches.

```python
from narada import Mailing, Recipient, Variant, send_mailing, get_mailing

result = send_mailing(Mailing(
    route="bulk",
    tags=["newsletter-42"],
    variants={
        "es": Variant(
            subject="Hola {{name}}",
            html="<p>Hola {{name}}</p><a href=\"{{unsubscribe}}\">Baja</a>",
            headers={"List-Unsubscribe": "<{{unsubscribe}}>"},
        ),
        "en": Variant(subject="Hi {{name}}", html="<p>Hi {{name}}</p>..."),
    },
    recipients=[
        Recipient("ana@example.com", "es",
                  {"name": "Ana", "unsubscribe": "https://example.com/u/1"},
                  reference="log-1", dedupe_key="newsletter-42:1"),
        # ...
    ],
))
result.counts            # {"pending": 29990, "suppressed": 8, "failed": 2}
result.problems          # recipients that will never be sent, with the reason
get_mailing(result.mailing_id).finished
```

- `send_mailing()` only writes to the database; `process_due()` sends the chunks
  (`MAILING_CHUNKS_PER_RUN`, 50 batch requests per run by default).
- **Variables** are `{{name}}` and nothing else: no logic, no filters. Values are
  HTML-escaped in the HTML body and used as they are in the subject, the text
  body and the headers. A recipient with a missing value, or with a line break in
  a value used in a header, is `failed` with the reason; the rest is sent.
- One provider is chosen for the whole mailing. Chunk sizes follow it: Postmark
  500 messages per request, Resend 100. Providers without a native batch
  (SendGrid for now, SMTP) get the messages one by one. `"batch": False` or
  `"batch_size": N` in a provider's configuration turn it off or lower it.
- Each recipient is an ordinary delivery: same states, events, suppression
  check and `PRE_SEND` hook (called once per recipient; `Rewrite` must leave
  exactly one address). Every state change and event carries the recipient's
  `reference`.
- A message the provider did not take leaves the batch and fails over one by
  one. A request refused as a whole is also retried one by one, which tells
  which message was wrong.
- A doubtful batch (timeout): on Resend the same request is repeated with the
  chunk's idempotency key; on Postmark each delivery is verified on its own.
- A rate limit (429) pauses the mailing and does not cut the provider.
- Mailings expire after `MAILING_EXPIRES_AFTER` (6 hours by default).
- Values are deleted when each delivery is sent, and the variant with its
  message, under the same retention rules as any body.

## What happens to a message

Each `to` recipient is one **delivery** with its own state:

`pending` → `sending` → `sent`, `doubtful`, `failed`, `blocked`, `suppressed` or `expired`

| The provider answers | Narada does |
|---|---|
| Accepted | `sent` |
| Connection error before sending, 5xx, 429 | tries the next provider; counts towards the breaker |
| 401/403 (key, account, unverified domain, credits) | tries the next provider and cuts this one at once |
| 400/422 about the content | `failed`; it would fail anywhere |
| Recipient refused | `suppressed`, and the address is blocked for every provider |
| Timeout or dropped connection after sending | `doubtful`; verified before going elsewhere |

`state` is what Narada did. What the provider reports later (delivered, bounced,
complained) goes to a separate `outcome` field, with the raw payload in
`outcome_raw`.

### Two time limits

- `SYNC_BUDGET` (10 s): total time `send()` may spend while your user waits,
  failover included. After that it returns `pending` and the sweep carries on.
  **Keep it below your web server's timeout** (gunicorn kills a worker after
  30 s by default).
- `ATTEMPT_TIMEOUT` (30 s): per attempt in the sweep, where nobody is waiting.

`pending` and `doubtful` are valid results of `send()`, not errors. Use
`send(envelope, sync=False)` to only record the message and let the sweep send it.

### Doubtful sends

When it is unknown whether a provider accepted a message, Narada asks it before
sending through another one (after 30 s, 60 s and 2 min; 10 s and 30 s for
`urgent` envelopes):

| Provider | How it is verified |
|---|---|
| Postmark | outbound message search by the `narada_id` metadata field, in the right stream |
| Resend | the same request is replayed with its `Idempotency-Key` |
| SendGrid | Email Logs search by recipient and time, then `custom_args` of each candidate (the API key needs the Email Activity scope) |
| SMTP and others | cannot be verified |

If it cannot be verified, the default is to send through another provider and
accept the risk of a duplicate (`ON_UNVERIFIABLE = "resend"`); set `"wait"` to
let it expire instead.

### Circuit breaker

After `FAILURES` (5) consecutive failures a provider is skipped for `COOLDOWN`
(5 min) and then tried again with a single probe. Account errors cut it at once,
with a cooldown that doubles each time (15 min up to 4 h). The state lives in the
database, so every process shares it.

## Suppression list

One list for all providers: a bounce or a complaint seen through one blocks the
address everywhere. It is checked when a message is recorded and again before
every attempt, for `to`, `cc` and `bcc`. `urgent` never skips it.

```python
from narada import suppression

suppression.suppress("ana@example.com", reason="manual", actor="roman", note="asked by phone")
suppression.unsuppress("ana@example.com", actor="roman")
suppression.is_suppressed("ana@example.com")
```

Narada owns **undeliverable** addresses only (bounces, complaints, refusals,
manual). Unsubscribes by preference belong to your application.

- `unsuppress()` also removes the address from the providers' own lists (a
  provider that still lists it would refuse it again). SendGrid unsubscribes are
  never touched. Postmark never allows a spam complaint to be removed; that is
  reported as `suppression_sync_failed`.
- `python manage.py narada_import_suppressions [--provider X] [--dry-run]` copies
  the providers' lists into Narada's.
- Pushing Narada's additions to the providers is off (`SUPPRESSION_SYNC["ADD"]`).

## Webhooks

Delivery events arrive through anymail's webhook views:

```python
urlpatterns = [path("anymail/", include("anymail.urls"))]
```

Configure each provider's webhook and its authentication as the
[anymail documentation](https://anymail.dev/en/stable/tips/securing_webhooks/)
explains. Narada listens to anymail's tracking signal, stores each event, updates
the delivery's `outcome` and suppresses on hard bounces and complaints (not on
blocks, which are about the sender, not the address).

## Hooks for your application

```python
NARADA = {
    "PRE_SEND": "myapp.mail.guard",          # before anything is sent
    "ON_STATE_CHANGE": "myapp.mail.changed", # every state change
    "ON_ERROR": "myapp.mail.problem",        # things to act on
    "NOTIFIERS": [
        "narada.notifiers.LoggingNotifier",
        {"class": "myapp.mail.Telegram", "events": ["provider_cut", "bounce_rate_high"]},
    ],
}
```

```python
from narada import Allow, Block, Rewrite

def guard(envelope):
    if emergency_stop():
        return Block("lockdown")                       # recorded as "blocked"
    if settings.DEBUG:
        return Rewrite(to=["sandbox@example.com"], cc=[], bcc=[])
    return Allow()
```

Signals in `narada.signals`: `delivery_state_changed`, `delivery_event_received`
and `suppression_changed`. They are sent after commit and are not durable; to
reconcile, use `narada.get_delivery(correlation_id)` and
`narada.changed_since(moment)`.

Events sent to notifiers: `provider_cut`, `provider_recovered`,
`provider_account_error`, `failover_used`, `doubtful_resolved`,
`doubtful_unresolved`, `delivery_failed`, `delivery_expired`,
`recipient_rejected`, `suppression_added`, `suppression_removed`,
`suppression_sync_failed`, `sweep_stale`, `bounce_rate_high`.

### A brake checked at sending time

`PRE_SEND` is asked once, when the message is recorded. `CAN_SEND` is asked right
before every attempt and every chunk of a mailing, so it also stops what is
already waiting:

```python
from narada import Allow, Block, Pause

def can_send(check):            # check.route, .recipient, .reference, .tags,
    if lockdown_is_on():        # .metadata, .mailing_id, .mailing_reference...
        return Block("lockdown")            # final: the delivery is "blocked"
    if migration_is_running():
        return Pause("migration")           # stays pending, asked again later
    return Allow()

NARADA = {"CAN_SEND": "myapp.mail.can_send"}
```

A paused delivery is asked about again after `CAN_SEND_PAUSE` (60 s, or the
`retry_after` of the `Pause`) and still expires. For a chunk of a mailing
`check.recipient` is empty: the answer applies to the whole variant. If
`CAN_SEND` raises, nothing is sent: the send is held and `can_send_failed` goes
to `ON_ERROR`.

### Is the sweep running?

Narada records each run. Have something independent check it:

```bash
python manage.py narada_check    # exit 0 if it ran recently, 1 if stale
```

```python
from narada import heartbeat
heartbeat.status()   # {"last_run_at": ..., "age": ..., "stale": False}
```

## More envelope options

`cc`, `bcc`, `reply_to`, `attachments` (`Attachment(filename, content, mimetype,
content_id=None)`; a `content_id` makes it inline), `headers`, `tags`,
`metadata`, `priority`, `urgent`, `expires_after`, `sync_budget`, `reference`
(whatever lets you rebuild the email later) and `dedupe_key` (two `send()` calls
with the same key create one message).

Untracked `cc`/`bcc` copies travel with the first delivery of the message. With
`track_copies=True` each `bcc` becomes its own delivery with its own state.

## Retention and privacy

```python
from datetime import timedelta

NARADA = {
    "RETENTION": {
        "BODY_ON_SUCCESS": 0,                    # body and attachments, once sent
        "BODY_ON_ERROR": timedelta(days=30),     # kept in full after a failure
        "PROVIDER_RAW": timedelta(days=30),      # raw provider responses
        "EVENTS": timedelta(days=90),            # webhook events
        "RECORDS": timedelta(days=90),           # the log rows themselves
    },
}
```

`0` deletes as soon as the message is finished, `None` keeps forever, and every
route can override them (`"retention": {...}` inside the route). Suppressions do
not expire. Anonymous daily counters per provider and route (`DailyStat`) are
kept after the rows are purged.

```python
from narada.retention import purge_address
purge_address("ana@example.com")   # erase one address from the log, now
```

Attachments are stored in Django's default file storage while a delivery is
alive, never in the database.

## Other settings

| Setting | Default | Meaning |
|---|---|---|
| `DEFAULT_SYNC` | `True` | `send()` tries inside the call |
| `RETRY_DELAYS` | `[60, 300, 900, 1800]` | waits when every provider of a route failed |
| `EXPIRES_AFTER` | `3600` | a delivery not accepted by then is `expired` |
| `VERIFY_DELAYS` / `URGENT_VERIFY_DELAYS` | `[30, 60, 120]` / `[10, 30]` | verification schedule |
| `BREAKER` | see above | `FAILURES`, `COOLDOWN`, `ACCOUNT_COOLDOWN`, `ACCOUNT_COOLDOWN_MAX` |
| `BOUNCE_RATE` | `{"THRESHOLD": 0.05, "MIN_SENT": 100}` | daily alert per provider |
| `TRACK_COPIES` | `False` | a delivery per `bcc` |
| `QUEUE` | `narada.queues.NoQueue` | or `RQQueue` / `CeleryQueue`, with `QUEUE_OPTIONS` |
| `ADMIN` | `False` | register the models in the Django admin |
| `BATCH_SIZE` | `200` | deliveries per sweep |
| `MAILING_CHUNKS_PER_RUN` | `50` | native batch requests per sweep |
| `MAILING_EXPIRES_AFTER` | `21600` | expiry of a mailing's deliveries |
| `MAILING_RATE_LIMIT_WAIT` | `10` | pause after a 429 without `Retry-After` |

Times are seconds or `timedelta`. Routes can override `expires_after`,
`retry_delays`, `verify_delays`, `on_unverifiable`, `track_copies` and
`retention`.

### Admin

With `ADMIN: True` the delivery log is read-only; the suppression list can be
added and removed there, with the acting user recorded. As in stock Django,
admin actions are not gated on the *change* permission: any staff user who can
see the suppression list can run the *unsuppress* action.

## DNS: do this before relying on failover

A message that fails over leaves through a different provider. For it not to
land in spam, **every** provider must be authorised for your sending domain:

- DKIM, with that provider's own selector;
- the provider included in your SPF record;
- a Return-Path (bounce domain) aligned with your DMARC policy.

## Known limits of this pre-release

- Not yet tested against live provider accounts.
- Native batches exist only for mailings, on Postmark and Resend; SendGrid and
  `send_many()` go one by one. Outside a mailing a 429 counts as a provider
  failure for the circuit breaker.
- Mailings have no `cc`/`bcc`, and Resend batches take no attachments (such a
  variant goes one by one).
- Removals made in a provider's dashboard are not mirrored back.
- With `track_copies`, `cc` addresses do not get their own delivery yet.
- The Celery queue adapter is untested.
- On Django 6.1 it runs with deprecation warnings: it still uses
  `get_connection()` rather than the new `MAILERS` setting.

## License

MIT.
