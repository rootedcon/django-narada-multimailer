#!/usr/bin/env python
"""Live tests against real provider accounts. THEY SEND REAL EMAIL.

Configuration comes from the environment or from a .env file at the repository
root (never committed). See scripts/live.env.example for the variables.

    python scripts/live_test.py check
    python scripts/live_test.py single
    python scripts/live_test.py verify
    python scripts/live_test.py failover
    python scripts/live_test.py mailing
    python scripts/live_test.py suppressions
    python scripts/live_test.py status

Options: --provider NAME (default: the first one configured), --yes (do not ask
before sending), --reset (start from an empty local database).
The delivery log is kept in .live/narada.sqlite3 so runs can be compared.
"""

import argparse
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LIVE_DIR = ROOT / ".live"
sys.path.insert(0, str(ROOT / "src"))

PREFIX = "NARADA_TEST_"


def load_env():
    """Read KEY=VALUE lines from .env without overriding the real environment."""
    path = ROOT / ".env"
    if not path.exists():
        return
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        value = value.strip().strip('"').strip("'")
        os.environ.setdefault(key.strip(), value)


def env(name, default=""):
    return os.environ.get(PREFIX + name, default).strip()


def mask(secret):
    return f"{secret[:4]}…({len(secret)} chars)" if secret else "(missing)"


# One entry per provider: add Resend or SendGrid here when their keys exist.
def provider_definitions():
    found = {}
    token = env("POSTMARK_TOKEN")
    if token:
        found["postmark"] = {
            "config": {"backend": "postmark", "connection": {"server_token": token}},
            "stream": env("POSTMARK_STREAM", "outbound"),
            "bulk_stream": env("POSTMARK_BULK_STREAM") or env("POSTMARK_STREAM", "outbound"),
            "secret": token,
            # Same backend with a token that cannot work, for the failover test.
            "broken": {"backend": "postmark", "connection": {"server_token": "invalid-token"}},
        }
    return found


def options_for(definition, stream_key):
    stream = definition.get(stream_key)
    return {"esp_extra": {"MessageStream": stream}} if stream else {}


def configure(name, definitions):
    """Standalone Django settings: one real provider plus a broken twin."""
    import django
    from django.conf import settings

    definition = definitions[name]
    LIVE_DIR.mkdir(exist_ok=True)
    settings.configure(
        SECRET_KEY="live-tests",
        USE_TZ=True,
        INSTALLED_APPS=["django.contrib.contenttypes", "anymail", "narada"],
        DATABASES={
            "default": {
                "ENGINE": "django.db.backends.sqlite3",
                "NAME": str(LIVE_DIR / "narada.sqlite3"),
            }
        },
        DEFAULT_FROM_EMAIL=env("FROM"),
        DEFAULT_AUTO_FIELD="django.db.models.BigAutoField",
        MEDIA_ROOT=str(LIVE_DIR / "media"),
        NARADA={
            "PROVIDERS": {name: definition["config"], "broken": definition["broken"]},
            "ROUTES": {
                "default": {
                    "providers": [name],
                    "options": {name: options_for(definition, "stream")},
                },
                "bulk": {
                    "providers": [name],
                    "options": {name: options_for(definition, "bulk_stream")},
                },
                "failover": {
                    "providers": ["broken", name],
                    "options": {
                        "broken": options_for(definition, "stream"),
                        name: options_for(definition, "stream"),
                    },
                },
            },
            # Keep everything so a run can be inspected afterwards.
            "RETENTION": {"BODY_ON_SUCCESS": None},
            "NOTIFIERS": [print_event],
        },
    )
    django.setup()
    from django.core.management import call_command

    call_command("migrate", verbosity=0)


def print_event(event, **details):
    print(f"   [event] {event}: {details}")


def confirm(args, what):
    print(f"\nAbout to: {what}")
    if args.yes:
        return
    if input("Send real email? [y/N] ").strip().lower() != "y":
        sys.exit("Cancelled.")


def recipients(count):
    """Addresses for a mailing: the list given, or plus-addressing of TO."""
    listed = [a.strip() for a in env("TO_LIST").split(",") if a.strip()]
    if listed:
        return [listed[i % len(listed)] for i in range(count)]
    local, _, domain = env("TO").partition("@")
    return [f"{local}+narada{i}@{domain}" for i in range(count)]


def show_delivery(row):
    print(
        f"   {row.recipient:40} state={row.state:10} outcome={row.outcome or '-':10} "
        f"provider={row.provider or '-'} id={row.provider_message_id or '-'}"
    )
    if row.state_reason:
        print(f"      reason: {row.state_reason}")
    for attempt in row.attempts.all():
        print(
            f"      attempt {attempt.number}: {attempt.provider} -> {attempt.result} "
            f"http={attempt.status_code} {attempt.duration_ms} ms {attempt.error_detail[:200]}"
        )


# ------------------------------------------------------------------ commands


def cmd_check(args, name, definition):
    print(f"Provider:    {name}")
    print(f"Credential:  {mask(definition['secret'])}")
    print(f"Stream:      {definition['stream']}  (bulk: {definition['bulk_stream']})")
    print(f"From:        {env('FROM') or '(missing)'}")
    print(f"To:          {env('TO') or '(missing)'}")
    print(f"Mailing:     {env('MAILING_SIZE', '5')} recipients -> {recipients(2)} ...")
    print(f"Database:    {LIVE_DIR / 'narada.sqlite3'}")
    from narada.providers import get_provider

    provider = get_provider(name)
    print(f"Batch limit: {provider.batch_limit}  max message: {provider.max_size} bytes")
    print("Nothing was sent.")


def cmd_single(args, name, definition):
    from narada import Envelope, send
    from narada.models import Delivery

    confirm(args, f"send ONE message to {env('TO')} through {name}")
    stamp = time.strftime("%H:%M:%S")
    result = send(
        Envelope(
            to=[env("TO")],
            subject=f"Narada live test: single ({stamp})",
            text="Plain body of the single-send test.",
            html="<p>HTML body of the <b>single-send</b> test.</p>",
            tags=["narada-live"],
            metadata={"test": "single"},
            reference=f"single-{stamp}",
        )
    )
    print(f"ok={result.ok} states={result.states}")
    for row in Delivery.objects.filter(message__uid=result.message_id):
        show_delivery(row)


def cmd_verify(args, name, definition):
    """Send, then ask the provider for the message until it is found."""
    from narada import Envelope, send
    from narada.models import Delivery
    from narada.providers import get_provider
    from narada.providers.base import VerifyResult

    confirm(args, f"send ONE message to {env('TO')} and measure when {name} can find it")
    result = send(
        Envelope(to=[env("TO")], subject="Narada live test: verify", text="Verification test.")
    )
    row = Delivery.objects.get(message__uid=result.message_id)
    show_delivery(row)
    if row.state != "sent":
        sys.exit("The message was not accepted; nothing to verify.")
    options = options_for(definition, "stream")
    begin = time.monotonic()
    for wait in (0, 1, 2, 3, 5, 10, 15, 30, 60):
        time.sleep(wait)
        verdict = VerifyResult.coerce(get_provider(name).verify(row, options=options, timeout=30))
        elapsed = time.monotonic() - begin
        print(f"   after {elapsed:5.1f} s: found={verdict.found} id={verdict.message_id} {verdict.detail}")
        if verdict.found:
            print(f"Indexing delay: at most {elapsed:.1f} s. Ids match: {verdict.message_id == row.provider_message_id}")
            return
    print("Not found after two minutes: check the stream and the token's server.")


def cmd_failover(args, name, definition):
    """First provider has an invalid token: account error, cut, then the real one."""
    from narada import Envelope, send
    from narada.models import Delivery, ProviderState

    confirm(args, f"send ONE message to {env('TO')}: 'broken' must fail and {name} must send it")
    ProviderState.objects.filter(name="broken").delete()
    result = send(
        Envelope(to=[env("TO")], subject="Narada live test: failover", text="Failover test.", route="failover")
    )
    for row in Delivery.objects.filter(message__uid=result.message_id):
        show_delivery(row)
    state = ProviderState.objects.filter(name="broken").first()
    print(f"Breaker of 'broken': open_until={getattr(state, 'open_until', None)} reason={getattr(state, 'reason', '')[:200]}")
    expected = result.ok and state is not None and state.open_until is not None
    print("PASS" if expected else "FAIL: expected an account error, a cut and a send through the real provider")


def cmd_mailing(args, name, definition):
    from narada import Mailing, Recipient, Variant, get_mailing, process_due, send_mailing
    from narada.models import Delivery, MailingChunk

    count = int(env("MAILING_SIZE", "5"))
    addresses = recipients(count)
    confirm(args, f"send a MAILING of {count} messages through {name} (stream {definition['bulk_stream']}) to {addresses[:3]}...")
    stamp = time.strftime("%H:%M:%S")
    variants = {
        "es": Variant(
            subject="Narada mailing: hola {{name}}",
            text="Hola {{name}}. Baja: {{unsub}}",
            html='<p>Hola <b>{{name}}</b></p><p><a href="{{unsub}}">Baja</a></p>',
            headers={"List-Unsubscribe": "<{{unsub}}>"},
        ),
        "en": Variant(
            subject="Narada mailing: hi {{name}}",
            text="Hi {{name}}. Unsubscribe: {{unsub}}",
            html='<p>Hi <b>{{name}}</b></p><p><a href="{{unsub}}">Unsubscribe</a></p>',
            headers={"List-Unsubscribe": "<{{unsub}}>"},
        ),
    }
    people = [
        Recipient(
            address,
            "es" if index % 2 == 0 else "en",
            {"name": f"Test <{index}> & Co", "unsub": f"https://example.com/u/{index}?a=1&b=2"},
            reference=f"mailing-{stamp}-{index}",
        )
        for index, address in enumerate(addresses)
    ]
    # One recipient without its values: it must fail alone.
    people.append(Recipient(addresses[0], "es", {"name": "No link"}, reference=f"mailing-{stamp}-broken"))
    begin = time.monotonic()
    result = send_mailing(Mailing(variants=variants, recipients=people, route="bulk", tags=["narada-live"]))
    print(f"Recorded in {time.monotonic() - begin:.2f} s: {result.counts}")
    for problem in result.problems:
        print(f"   problem: {problem.recipient} {problem.state}: {problem.reason}")
    begin = time.monotonic()
    summary = process_due()
    print(f"process_due in {time.monotonic() - begin:.2f} s: chunks={summary['chunks']} processed={summary['processed']}")
    for chunk in MailingChunk.objects.filter(mailing__uid=result.mailing_id):
        print(f"   chunk {chunk.provider} state={chunk.state} size={chunk.size} accepted={chunk.accepted} {chunk.duration_ms} ms error={chunk.error}")
    for row in Delivery.objects.filter(message__mailing__uid=result.mailing_id):
        show_delivery(row)
    status = get_mailing(result.mailing_id)
    print(f"Final: {status.counts} finished={status.finished}")
    expected = status.counts == {"sent": count, "failed": 1}
    print("PASS" if expected else f"FAIL: expected {count} sent and 1 failed")


def cmd_suppressions(args, name, definition):
    """Read the provider's suppression list; nothing is written or sent."""
    from narada import suppression
    from narada.providers import get_provider

    seen, new = suppression.import_from_provider(get_provider(name), dry_run=True)
    print(f"{name}: {seen} suppressed addresses read, {new} not yet in Narada's list (dry run).")


def cmd_status(args, name, definition):
    from narada.models import DailyStat, Delivery, ProviderState

    print("Last 20 deliveries:")
    for row in Delivery.objects.order_by("-pk")[:20]:
        show_delivery(row)
    print("Breakers:")
    for state in ProviderState.objects.all():
        print(f"   {state.name}: failures={state.consecutive_failures} open_until={state.open_until}")
    print("Counters:")
    for stat in DailyStat.objects.order_by("day", "provider"):
        print(f"   {stat.day} {stat.provider or '-':10} {stat.route:10} attempts={stat.attempts} errors={stat.attempt_errors} sent={stat.sent} failed={stat.failed} failovers={stat.failovers}")


COMMANDS = {
    "check": cmd_check,
    "single": cmd_single,
    "verify": cmd_verify,
    "failover": cmd_failover,
    "mailing": cmd_mailing,
    "suppressions": cmd_suppressions,
    "status": cmd_status,
}


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=COMMANDS)
    parser.add_argument("--provider")
    parser.add_argument("--yes", action="store_true")
    parser.add_argument("--reset", action="store_true")
    args = parser.parse_args()

    load_env()
    definitions = provider_definitions()
    if not definitions:
        sys.exit(f"No provider configured. Set {PREFIX}POSTMARK_TOKEN (see scripts/live.env.example).")
    name = args.provider or next(iter(definitions))
    if name not in definitions:
        sys.exit(f"Provider '{name}' is not configured. Available: {sorted(definitions)}")
    missing = [PREFIX + key for key in ("FROM", "TO") if not env(key)]
    if missing:
        sys.exit(f"Missing in the environment or .env: {', '.join(missing)}")
    if args.reset and (LIVE_DIR / "narada.sqlite3").exists():
        (LIVE_DIR / "narada.sqlite3").unlink()
    configure(name, definitions)
    COMMANDS[args.command](args, name, definitions[name])


if __name__ == "__main__":
    main()
