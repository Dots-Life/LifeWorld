"""Persist delegated decision constraints across independently committed calls."""

from copy import deepcopy
from dataclasses import asdict
import json

from lifeworld.apps.kernel_protocol import KernelIntent
from lifeworld.kernel.registry import CommandRejected
from .authority import ActorAuthorityError
from .constraints import enforce_constraints_on_intents


class OperationGuard:
    def __init__(self, constraints, subject_ref):
        self.constraints = deepcopy(constraints)
        self.subject_ref = subject_ref
        self.executed = []
        self.reference = None
        self.context = None

    def bind(self, context):
        if self.reference is None:
            key = json.dumps(
                [context.actor_id, context._actor_policy_id, context.request_id]
            )
            self.reference = {"instance_id": context.instance_id, "key": key}
            self.context = context
            self._save()
        return deepcopy(self.reference)

    @classmethod
    def restore(cls, reference, context):
        owner = context.runtime.host.instances[reference["instance_id"]]
        row = owner.state["delegated_authority"][reference["key"]]
        guard = cls(row["constraints"], row["subject_ref"])
        guard.reference, guard.context = deepcopy(reference), context
        return guard

    def _load(self):
        if self.reference is not None:
            owner = self.context.runtime.host.instances[self.reference["instance_id"]]
            row = owner.state["delegated_authority"][self.reference["key"]]
            self.constraints = deepcopy(row["constraints"])
            self.executed = [KernelIntent(**value) for value in row["executed"]]

    def _save(self):
        from lifeworld.plugins.context import PluginContext

        owner = self.context.runtime.host.instances[self.reference["instance_id"]]
        port = PluginContext(
            owner,
            transaction=self.context._transaction,
            request_id=self.context.request_id,
        )
        port._apply_changes(
            [
                dict(
                    path=["delegated_authority", self.reference["key"]],
                    operation="set",
                    value=dict(
                        constraints=deepcopy(self.constraints),
                        subject_ref=self.subject_ref,
                        executed=[asdict(intent) for intent in self.executed],
                    ),
                )
            ]
        )

    def __call__(self, intent):
        self._load()
        try:
            enforce_constraints_on_intents(
                self.constraints,
                subject_ref=self.subject_ref,
                intents=tuple([*self.executed, intent]),
            )
        except ActorAuthorityError as exc:
            raise CommandRejected("actor_operation_denied", str(exc)) from exc
        self.executed.append(intent)
        if self.reference is not None:
            self._save()
