"""Narrow clock and randomness APIs for trusted content backends.

These interfaces prevent accidental use of controller capabilities. They are
not a Python-code sandbox; the Agent/Engine boundary remains separate runtimes.
"""

from .kernel_protocol import CapabilityDenied


class AppClock:
    def __init__(self, clock):
        self._clock = clock

    @property
    def timezone(self):
        return self._clock.timezone

    @property
    def epoch(self):
        return self._clock.epoch

    def now(self):
        return self._clock.now()

    def seconds(self):
        return self._clock.seconds()

    def iso(self):
        return self._clock.iso()

    def at(self, seconds):
        return self._clock.at(seconds)

    def iso_at(self, seconds):
        return self._clock.iso_at(seconds)

    def sec_of(self, value):
        return self._clock.sec_of(value)

    def parse_datetime(self, value, *, label="datetime"):
        return self._clock.parse_datetime(value, label=label)


class AppRandom:
    def __init__(self, random, app_id):
        self._random, self._app_id = random, app_id

    def stream(self, name):
        if name != self._app_id and not str(name).startswith(self._app_id + ":"):
            raise CapabilityDenied("an App may only use its own random streams")
        return self._random.stream(name)
