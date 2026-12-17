"""Freeze verifier evidence at the native terminal (v3.6 I-11).

The trial binds an observer through ``bind_live_terminal_observer``. When a
LifeWorld harness has committed its terminal result (native exit receipt plus
the immutable final delivery), it signals ``terminal_observed`` and then
``evidence_high_water``; the trial persists the terminal observation and the
environment captures the verifier input cut. World activity that continues
afterwards (Actors, scheduled events, controller cleanup) still runs but is not
part of the scored evidence.

The signal is best effort for the harness and idempotent: a second terminal
signal (resumed turns, retried finalization) is ignored. Without an observer
(non-trial callers, manual runs) nothing happens and verification keeps its
verify-time collection, which the environment records as
``evidence_frozen_at_agent_end: false``.
"""

from __future__ import annotations

from typing import Awaitable, Callable

TerminalObserver = Callable[[str], Awaitable[None]]


class TerminalEvidenceMixin:
    _terminal_observer: TerminalObserver | None = None
    _terminal_signalled: bool = False

    def bind_live_terminal_observer(self, observer: TerminalObserver) -> None:
        self._terminal_observer = observer
        self._terminal_signalled = False

    async def signal_native_terminal(self) -> bool:
        """Report the committed native terminal once; return True if signalled."""
        observer = self._terminal_observer
        if observer is None or self._terminal_signalled:
            return False
        # Mark first: a cancellation between the two stages must not let a
        # later duplicate signal re-run the persistence step.
        self._terminal_signalled = True
        await observer("terminal_observed")
        await observer("evidence_high_water")
        return True
