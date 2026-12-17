"""Task-owned history programs: describe ordinary business calls, never World state.

An opening.py exports build(history). The compiler supplies this recorder, then
validates and executes its JSON program through installed App/organization ports.
"""

from __future__ import annotations
from copy import deepcopy
import random


class History:
    def __init__(
        self, *, seed: int, starts_at: str, parameters: dict, references: dict
    ):
        self.random = random.Random(seed)
        self.parameters = deepcopy(parameters)
        self.references = deepcopy(references)
        self._at = starts_at
        self._steps = []

    def at(self, instant: str):
        self._at = instant
        return self

    @staticmethod
    def result(step: str, pointer: str = ""):
        return {"$result": {"step": step, "pointer": pointer}}

    @staticmethod
    def ref(key: str, kind: str | None = None):
        return {"$ref": key, **({"kind": kind} if kind else {})}

    def app(
        self,
        key: str,
        app: str,
        operation: str,
        inputs: dict,
        *,
        actor="",
        expected=None,
    ):
        self._steps.append(
            dict(
                id=key,
                at=self._at,
                kind="app",
                target=app,
                actor=actor,
                operation=operation,
                inputs=deepcopy(inputs),
                expected=deepcopy(expected or []),
            )
        )
        return self.result(key)

    def organization(
        self,
        key: str,
        instance: str,
        actor: str,
        operation: str,
        inputs: dict,
        *,
        expected=None,
    ):
        self._steps.append(
            dict(
                id=key,
                at=self._at,
                kind="organization",
                target=instance,
                actor=actor,
                operation=operation,
                inputs=deepcopy(inputs),
                expected=deepcopy(expected or []),
            )
        )
        return self.result(key)

    def check(self, key: str, actual, expected):
        self._steps.append(
            dict(
                id=key,
                at=self._at,
                kind="check",
                actual=deepcopy(actual),
                expected=deepcopy(expected),
            )
        )

    def actor(self, key: str, actor: str, action: str, inputs: dict, *, outcome: str, expected=None):
        """Replay one action declared for this Task's person, with their grants.

        ``action`` and ``outcome`` are exact Task declarations, not a raw kernel
        capability. No model is called and no actor authority is added by history.
        """
        self._steps.append(dict(
            id=key, at=self._at, kind="actor", target=actor, operation=action,
            inputs=deepcopy(inputs), outcome=outcome, expected=deepcopy(expected or []),
        ))
        return self.result(key)

    def program(self):
        return deepcopy(self._steps)
