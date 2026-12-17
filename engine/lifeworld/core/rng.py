"""Deterministic randomness.

All stochastic behavior in the world (event sampling, price jitter, review
generation) must draw from a single seeded RNG so that a run is fully
reproducible. Systems never call the global ``random`` module directly; they
request a named sub-stream from the DeterministicRNG, which keeps each
consumer's draws independent yet reproducible.
"""

from __future__ import annotations

import hashlib
import random


class DeterministicRNG:
    """A seeded RNG that hands out independent named sub-streams.

    Two consumers asking for different names get statistically independent
    streams; the same name + same master seed always yields the same stream.
    This lets us add a new system without perturbing the draws of existing ones
    (which would happen if everyone shared one global RNG).
    """

    def __init__(self, seed: int):
        self.seed = seed
        self._streams: dict[str, random.Random] = {}
        self.before_access = None

    def stream(self, name: str) -> random.Random:
        """Get (or create) the named sub-stream."""
        if self.before_access is not None:
            self.before_access()
        if name not in self._streams:
            # Derive a stable sub-seed from master seed + name.
            h = hashlib.sha256(f"{self.seed}:{name}".encode()).hexdigest()
            sub_seed = int(h[:16], 16)
            self._streams[name] = random.Random(sub_seed)
        return self._streams[name]

    def transaction_checkpoint(self):
        streams = dict(self._streams)
        states = self.state()

        def restore():
            self._streams = streams
            for name, stream in streams.items():
                stream.setstate(states[name])

        return restore, None

    def state(self) -> dict:
        """Serialize all stream states (for snapshotting)."""
        return {name: rng.getstate() for name, rng in self._streams.items()}

    def restore(self, state: dict) -> None:
        self._streams.clear()
        for name, st in state.items():
            self.stream(name).setstate(_to_tuples(st))


def _to_tuples(obj):
    if isinstance(obj, list):
        return tuple(_to_tuples(x) for x in obj)
    return obj
