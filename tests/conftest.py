from datetime import timedelta

import pytest
from django.utils import timezone

from narada import clock
from narada.providers.simulated import SimulatedProvider

SIMULATED = "narada.providers.simulated.SimulatedProvider"


def narada_settings(**extra):
    """Two simulated providers, p1 then p2, on the default route."""
    base = {
        "PROVIDERS": {
            "p1": {"class": SIMULATED, "cost_per_1000": 1.0},
            "p2": {"class": SIMULATED, "cost_per_1000": 0.4},
        },
    }
    base.update(extra)
    return base


@pytest.fixture(autouse=True)
def _reset_simulated():
    SimulatedProvider.reset()
    yield
    SimulatedProvider.reset()


@pytest.fixture
def two_providers(settings):
    settings.NARADA = narada_settings()
    return settings


class MovableClock:
    """Lets a test jump forward in time."""

    def __init__(self):
        self.offset = timedelta()

    def now(self):
        return timezone.now() + self.offset

    def advance(self, seconds):
        self.offset += timedelta(seconds=seconds)


@pytest.fixture
def moving_clock(monkeypatch):
    movable = MovableClock()
    monkeypatch.setattr(clock, "now", movable.now)
    return movable
