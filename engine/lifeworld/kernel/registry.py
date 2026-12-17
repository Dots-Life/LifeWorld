"""Command/query registration and single-writer transaction revision tracking."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from typing import Any

from .commands import CommandEnvelope, CommandPlan
from ..core.evidence import EvidenceRegistry

CommandHandler = Callable[[CommandEnvelope], CommandPlan]
QueryHandler = Callable[[dict[str, Any], str, str, dict[str, Any]], dict[str, Any]]
Invariant = Callable[[], None]


class CommandRejected(ValueError):
    def __init__(self, code: str, message: str, *, retryable: bool = False):
        super().__init__(message)
        self.code = code
        self.retryable = retryable

    def result(self):
        return {"message": str(self), **({"retryable": True} if self.retryable else {})}


class InvariantViolation(RuntimeError):
    """A post-application invariant failure; always faults the World."""


class KernelRegistry:
    def __init__(self) -> None:
        self.evidence = EvidenceRegistry()
        self._commands: dict[str, tuple[CommandHandler, str, bool]] = {}
        self._queries: dict[str, tuple[QueryHandler, str]] = {}
        self._invariants: dict[str, Invariant] = {}
        self._commit_validators: dict[str, Invariant] = {}
        self._resource_resolvers = {}

    def register_resource_resolver(self, prefix, resolver):
        if not prefix.endswith(":") or prefix in self._resource_resolvers:
            raise ValueError("resource namespace requires one authoritative resolver")
        self._resource_resolvers[prefix] = resolver

    def resource_aliases(self, reference):
        for prefix, resolver in self._resource_resolvers.items():
            if reference.startswith(prefix):
                return tuple(dict.fromkeys((reference, *resolver(reference))))
        return (reference,)

    def register_command(
        self,
        kind: str,
        handler: CommandHandler,
        *,
        producer_system: str | None = None,
        preserve_event_source: bool = False,
    ) -> None:
        if not kind or kind in self._commands:
            raise ValueError(f"duplicate or empty command registration: {kind}")
        if producer_system is None:
            owner = getattr(handler, "__self__", None)
            producer_system = str(getattr(owner, "name", "")).strip()
        producer_system = str(producer_system).strip()
        if preserve_event_source and kind != "kernel.publish_event":
            raise ValueError(
                f"{kind}: only kernel.publish_event may preserve event source"
            )
        if preserve_event_source and producer_system:
            raise ValueError(
                f"{kind}: source-preserving commands cannot declare a producer_system"
            )
        self._commands[kind] = (
            handler,
            producer_system,
            bool(preserve_event_source),
        )

    def register_query(
        self,
        capability: str,
        handler: QueryHandler,
        *,
        producer_system: str | None = None,
    ) -> None:
        if not capability or capability in self._queries:
            raise ValueError(f"duplicate or empty query registration: {capability}")
        if producer_system is None:
            owner = getattr(handler, "__self__", None)
            producer_system = getattr(owner, "name", "")
        if type(producer_system) is not str:
            raise TypeError(f"query producer must be a string: {capability}")
        self._queries[capability] = (handler, producer_system)

    def register_invariant(self, name: str, invariant: Invariant) -> None:
        if not name or name in self._invariants:
            raise ValueError(f"duplicate or empty invariant registration: {name}")
        self._invariants[name] = invariant

    def register_commit_validator(self, name: str, validator: Invariant) -> None:
        """Business constraints checked after all transaction steps are visible.

        CommandRejected here rolls back the pending commit without a fault.
        Existing invariants still fault the World on every failure.
        """
        if not name or name in self._commit_validators:
            raise ValueError(f"duplicate or empty commit validator: {name}")
        self._commit_validators[name] = validator

    def check_commit_validators(self) -> None:
        for _name, validator in sorted(self._commit_validators.items()):
            validator()

    def plan(self, command: CommandEnvelope) -> CommandPlan:
        registration = self._commands.get(command.kind)
        if registration is None:
            raise CommandRejected(
                "unsupported_command", f"unsupported kernel command: {command.kind}"
            )
        handler, producer_system, preserve_event_source = registration
        plan = handler(command)
        if not isinstance(plan, CommandPlan):
            raise TypeError(
                f"command handler {command.kind!r} did not return CommandPlan"
            )
        if plan.events and not preserve_event_source:
            if not producer_system:
                raise TypeError(
                    f"command handler {command.kind!r} emits events but has no "
                    "producer_system"
                )
            plan = replace(
                plan,
                events=tuple(
                    replace(event, source=f"system:{producer_system}")
                    for event in plan.events
                ),
            )
        return plan

    def query(
        self,
        capability: str,
        payload: dict[str, Any],
        actor_ref: str,
        resource_ref: str,
        constraints: dict[str, Any],
    ) -> dict[str, Any]:
        registration = self._queries.get(capability)
        if registration is None:
            raise CommandRejected(
                "unsupported_query", f"unsupported kernel query: {capability}"
            )
        handler, _producer_system = registration
        return handler(payload, actor_ref, resource_ref, constraints)

    def check_invariants(self) -> None:
        for name, invariant in sorted(self._invariants.items()):
            try:
                invariant()
            except Exception as exc:
                raise InvariantViolation(f"{name}: {exc}") from exc

    def command_kinds(self) -> tuple[str, ...]:
        return tuple(sorted(self._commands))

    def command_producers(self) -> dict[str, str]:
        return {
            kind: registration[1]
            for kind, registration in sorted(self._commands.items())
        }

    def query_capabilities(self) -> tuple[str, ...]:
        return tuple(sorted(self._queries))

    def query_producers(self) -> dict[str, str]:
        return {
            capability: registration[1]
            for capability, registration in sorted(self._queries.items())
        }


class UnitOfWork:
    """Tracks aggregate revisions inside the kernel's serialized commit window."""

    def __init__(self, registry: KernelRegistry) -> None:
        self.registry = registry
        self.revisions: dict[str, int] = {}

    def validate_revision(
        self,
        command: CommandEnvelope,
        revisions: dict[str, int] | None = None,
    ) -> None:
        if command.aggregate_ref and command.expected_revision is not None:
            source = revisions if revisions is not None else self.revisions
            actual = source.get(command.aggregate_ref, 0)
            if actual != command.expected_revision:
                raise CommandRejected(
                    "revision_conflict",
                    f"revision conflict for {command.aggregate_ref}: "
                    f"expected {command.expected_revision}, actual {actual}",
                )

    def refs_for(self, command: CommandEnvelope, plan: CommandPlan) -> tuple[str, ...]:
        refs = plan.changed_refs or (
            (command.aggregate_ref,) if command.aggregate_ref else ()
        )
        return tuple(dict.fromkeys(ref for ref in refs if ref))

    def preview(
        self,
        command: CommandEnvelope,
        plan: CommandPlan,
        revisions: dict[str, int],
    ) -> dict[str, int]:
        updates: dict[str, int] = {}
        for ref in self.refs_for(command, plan):
            revision = revisions.get(ref, 0) + 1
            revisions[ref] = revision
            updates[ref] = revision
        return updates

    def commit(self, updates: dict[str, int]) -> None:
        self.revisions.update(updates)

    def snapshot(self) -> dict[str, int]:
        return dict(self.revisions)

    def restore(self, state: dict[str, Any]) -> None:
        if type(state) is not dict:
            raise ValueError("invalid UnitOfWork snapshot")
        revisions: dict[str, int] = {}
        for owner_ref, revision in state.items():
            if type(owner_ref) is not str or not owner_ref:
                raise ValueError("UnitOfWork owner refs must be non-empty strings")
            if type(revision) is not int or revision < 0:
                raise ValueError("UnitOfWork revisions must be non-negative integers")
            revisions[owner_ref] = revision
        self.revisions = revisions
