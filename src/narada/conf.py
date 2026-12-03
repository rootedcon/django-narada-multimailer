"""Settings access: every option has a default, NARADA in settings overrides it."""

from dataclasses import dataclass, field
from datetime import timedelta

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.utils.module_loading import import_string

POLICIES = ("priority", "weighted", "cheapest_available")

DEFAULTS = {
    # name -> {"backend": ..., "cost_per_1000": ..., "connection": {...}, ...}
    "PROVIDERS": None,
    # name -> {"providers": [...], "policy": ..., "options": {...}, overrides}
    "ROUTES": None,
    "DEFAULT_ROUTE": "default",
    # callable(provider_name, provider_config) -> dict of backend kwargs
    "CREDENTIALS": None,
    # send() tries inside the call unless told otherwise.
    "DEFAULT_SYNC": True,
    # Total seconds send() may spend with the caller waiting, failover included.
    "SYNC_BUDGET": 10,
    # Per-attempt timeout inside send().
    "SYNC_ATTEMPT_TIMEOUT": 10,
    # Per-attempt timeout in process_due, where nobody is waiting.
    "ATTEMPT_TIMEOUT": 30,
    # Waits between full passes over a route when every provider failed.
    "RETRY_DELAYS": [60, 300, 900, 1800],
    "EXPIRES_AFTER": 3600,
    # Waits before each verification of a doubtful send.
    "VERIFY_DELAYS": [30, 60, 120],
    "URGENT_VERIFY_DELAYS": [10, 30],
    # "resend" through another provider, or "wait" until the delivery expires.
    "ON_UNVERIFIABLE": "resend",
    "BREAKER": {
        "FAILURES": 5,
        "COOLDOWN": 300,
        "ACCOUNT_COOLDOWN": 900,
        "ACCOUNT_COOLDOWN_MAX": 14400,
        "PROBE_TIMEOUT": 120,
    },
    "RETENTION": {
        "BODY_ON_SUCCESS": 0,
        "BODY_ON_ERROR": timedelta(days=30),
        "PROVIDER_RAW": timedelta(days=30),
        "EVENTS": timedelta(days=90),
        "RECORDS": timedelta(days=90),
    },
    # Changes carried to the providers' own lists. Removing is on because a
    # provider that still suppresses the address would reject it again.
    "SUPPRESSION_SYNC": {"REMOVE": True, "ADD": False, "MAX_ATTEMPTS": 6},
    "PURGE_EVERY": 3600,
    # Register Narada's models in the Django admin.
    "ADMIN": False,
    "TRACK_COPIES": False,
    # callable(envelope) -> Allow() | Block(reason) | Rewrite(...) | None
    "PRE_SEND": None,
    # callable(SendCheck) -> Allow() | Block(reason) | Pause(reason) | None,
    # asked right before every attempt and every chunk of a mailing.
    "CAN_SEND": None,
    # Seconds a paused send waits before CAN_SEND is asked again.
    "CAN_SEND_PAUSE": 60,
    # callable(**kwargs), same kwargs as the delivery_state_changed signal
    "ON_STATE_CHANGE": None,
    # callable(event, **details) for problems the application should act on
    "ON_ERROR": None,
    "QUEUE": "narada.queues.NoQueue",
    # RQQueue: {"queue": "email"}; CeleryQueue: kwargs for apply_async.
    "QUEUE_OPTIONS": {},
    # Callables (event, **details), dotted paths, or {"class", "events", ...}.
    "NOTIFIERS": ["narada.notifiers.LoggingNotifier"],
    # Alert when a provider's bounces today pass this share of what it sent.
    "BOUNCE_RATE": {"THRESHOLD": 0.05, "MIN_SENT": 100},
    # Deliveries claimed per process_due run.
    "BATCH_SIZE": 200,
    # Mailings: a bulk send needs longer than one message to leave.
    "MAILING_EXPIRES_AFTER": 21600,
    # Native batch requests sent per process_due run.
    "MAILING_CHUNKS_PER_RUN": 50,
    # Wait after a rate limit when the provider does not say how long.
    "MAILING_RATE_LIMIT_WAIT": 10,
    # A delivery stuck in "sending" this long is treated as a crashed attempt.
    "STALE_SENDING_AFTER": 300,
    # The sweep is reported stale when it has not run for this long.
    "HEARTBEAT_MAX_AGE": 600,
}

_NESTED = ("BREAKER", "RETENTION", "SUPPRESSION_SYNC", "BOUNCE_RATE")


def get(name):
    """Return one setting, merging nested dictionaries with their defaults."""
    user = getattr(settings, "NARADA", None) or {}
    if name not in DEFAULTS:
        raise KeyError(f"Unknown NARADA setting: {name}")
    if name in _NESTED:
        return {**DEFAULTS[name], **(user.get(name) or {})}
    return user.get(name, DEFAULTS[name])


def seconds(value):
    """Accept seconds or a timedelta; None means 'never'."""
    if value is None:
        return None
    if isinstance(value, timedelta):
        return value.total_seconds()
    return float(value)


def load_callable(value):
    if value is None or callable(value):
        return value
    return import_string(value)


def providers_config():
    """Declared providers; without any, Django's own EMAIL_BACKEND is the provider."""
    declared = get("PROVIDERS")
    if not declared:
        return {"default": {"backend": "django"}}
    return dict(declared)


@dataclass(frozen=True)
class Route:
    name: str
    providers: tuple
    policy: str = "priority"
    weights: dict = field(default_factory=dict)
    options: dict = field(default_factory=dict)
    overrides: dict = field(default_factory=dict)

    def setting(self, name):
        """Route-level value if set, else the global one."""
        key = name.lower()
        if name in _NESTED:
            return {**get(name), **(self.overrides.get(key) or {})}
        if key in self.overrides:
            return self.overrides[key]
        return get(name)


_ROUTE_KEYS = {"providers", "policy", "weights", "options"}


def routes():
    """Declared routes plus the implicit default one over every provider."""
    declared_providers = providers_config()
    result = {}
    for name, cfg in (get("ROUTES") or {}).items():
        names = tuple(cfg.get("providers") or declared_providers)
        unknown = [p for p in names if p not in declared_providers]
        if unknown:
            raise ImproperlyConfigured(
                f"NARADA route '{name}' uses undeclared providers: {unknown}"
            )
        policy = cfg.get("policy", "priority")
        if policy not in POLICIES:
            raise ImproperlyConfigured(
                f"NARADA route '{name}' has unknown policy '{policy}'"
            )
        result[name] = Route(
            name=name,
            providers=names,
            policy=policy,
            weights=dict(cfg.get("weights") or {}),
            options=dict(cfg.get("options") or {}),
            overrides={k: v for k, v in cfg.items() if k not in _ROUTE_KEYS},
        )
    default_name = get("DEFAULT_ROUTE")
    if default_name not in result:
        result[default_name] = Route(
            name=default_name, providers=tuple(declared_providers)
        )
    return result


def get_route(name=None, fallback=False):
    """Resolve a route; a named route that does not exist is an error."""
    available = routes()
    if name is None:
        return available[get("DEFAULT_ROUTE")]
    if name in available:
        return available[name]
    if fallback:
        return available[get("DEFAULT_ROUTE")]
    raise ImproperlyConfigured(f"NARADA route '{name}' is not defined")
