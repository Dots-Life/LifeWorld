"""Transaction-local undo for state owners touched by an unpublished commit.

The Kernel write lock prevents observation while reducers build the candidate.
Owners are enrolled lazily, before their first reduction; unrelated owners and
the committed event journal are never copied. File owners additionally hold
their own lock until the candidate is either installed or abandoned.
"""

from copy import deepcopy


class MutationScope:
    def __init__(self, kernel):
        self.kernel = kernel
        self._owners = {}
        self._releases = []
        self._active = True
        self._counters = kernel.context.bus.snapshot_counters()

    def enlist(self, owner):
        if not self._active or id(owner) in self._owners:
            return
        # Runtime state owners may provide a cheaper checkpoint than their
        # durable snapshot (which also validates release and authority metadata).
        checkpoint = getattr(owner, "transaction_checkpoint", None)
        if checkpoint is not None:
            restore, release = checkpoint()
            self._owners[id(owner)] = restore
            if release is not None:
                self._releases.append(release)
        else:
            state = deepcopy(owner.snapshot())
            self._owners[id(owner)] = lambda: owner.restore(state)

    def finish(self):
        self._active = False
        self._owners.clear()
        self._release()

    def abort(self):
        self._active = False
        try:
            for restore in reversed(tuple(self._owners.values())):
                restore()
            self.kernel.context.bus.restore_counters(self._counters)
        finally:
            self._owners.clear()
            self._release()

    def _release(self):
        while self._releases:
            self._releases.pop()()
