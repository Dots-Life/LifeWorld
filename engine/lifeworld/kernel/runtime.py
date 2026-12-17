"""Single-writer Kernel with atomic unpublished mutations and durable commits."""

from __future__ import annotations

from lifeworld.core.identifiers import new_identifier

import traceback
from copy import deepcopy
from dataclasses import asdict, replace
from threading import RLock
from typing import Any

from ..apps.kernel_protocol import (
    KernelBackend,
    KernelCapabilityGrant,
    KernelIntentBatch,
    KernelQuery,
    KernelResult,
)
from ..core.commit_envelope import (
    KernelCommitCandidate,
    KernelCommitContractError,
)
from ..core.causality import (
    CAUSAL_ENVELOPE_FIELDS,
    CausalContractError,
    CausalGraph,
    DerivedCausalSource,
    DerivedCausalSourceRegistry,
    ExternalDriverPlanRegistry,
    RealizedCausalLedger,
)
from ..core.event_contracts import (
    CAUSAL_ROLE_EXTERNAL_DRIVER_ONLY,
    EventContractError,
)
from ..core.events import CATEGORY_SYSTEM, ENGINE_VERSION, Event
from .commands import CommandEnvelope, CommandPlan, EffectRequest
from .event_store import EventStore
from .outbox import TransactionalOutbox
from .incidents import IncidentJournal, WorldFaultedError
from .projections import ProjectionHost
from .registry import CommandRejected, KernelRegistry, UnitOfWork
from .scheduler import ScheduledCommand, TemporalScheduler


class TransactionalEventPort:
    """Publish events through Kernel; preserve in-transaction event cascades."""

    def __init__(self, runtime):
        self._runtime = runtime

    def publish(self, event: Event, *, new_chain: bool = False) -> Event:
        bus = self._runtime.context.bus
        if bus.in_transaction or bus.is_dispatching:
            return bus.publish(event, new_chain=new_chain)
        return self._runtime.publish_external_event(event)


class KernelRuntime(KernelBackend):
    """Serialize writes, abort business refusals, and diagnose program defects.

    Reducers build an unpublished candidate under the write lock. Touched state
    owners enroll before mutation, so rejection can restore just that candidate.
    Once installed, a commit is never undone by a subsequent delivery failure.
    """

    _MAX_DUE_PER_SETTLE = 10000
    _FATAL_SCHEDULE_REJECTIONS = frozenset({"unsupported_command"})

    def __init__(self, context: Any):
        self.context = context
        self.registry = KernelRegistry()
        self.scheduler = TemporalScheduler()
        self.event_store = EventStore()
        self.external_driver_plans = ExternalDriverPlanRegistry()
        self.derived_causal_sources = DerivedCausalSourceRegistry()
        self.realized_causal_ledger = RealizedCausalLedger(
            self.external_driver_plans,
            self.derived_causal_sources,
        )
        self._replaying_events = False
        self._causal_working_ledger: RealizedCausalLedger | None = None
        self.unit_of_work = UnitOfWork(self.registry)
        self.outbox = TransactionalOutbox()
        self.projections = ProjectionHost(context.clock, context.bus.contracts)
        self.event_port = TransactionalEventPort(self)
        self._receipts: dict[str, dict[str, Any]] = {}
        self._write_lock = RLock()
        self.incidents = IncidentJournal()
        self._fault: dict[str, Any] | None = None
        self._mutation = None
        self.context.bus.before_handler = self._before_reduction
        self.scheduler.before_change = lambda: self.enlist(self.scheduler)
        self.context.rng.before_access = lambda: self.enlist(self.context.rng)
        self.context.bus.subscribe_all(
            self.event_store.record,
            priority=10000,
            subscriber_name="kernel_event_store",
        )
        self.context.bus.subscribe_all(
            self._project_external_event,
            priority=10001,
            subscriber_name="kernel_external_projection",
        )
        for contract in self.context.bus.contracts.catalog():
            self.context.bus.subscribe(
                contract.event_type,
                self._validate_causal_dispatch,
                priority=-10_000,
                subscriber_name="kernel_causal_ledger",
            )
        self.registry.register_command(
            "kernel.publish_event",
            self._publish_event_plan,
            preserve_event_source=True,
        )
        self.registry.register_command(
            "kernel.schedule.reject",
            self._reject_scheduled_plan,
            producer_system="scheduler",
        )
        self.registry.register_query("kernel.event_chain.read", self._query_event_chain)

    @property
    def status(self) -> str:
        return "FAULTED" if self._fault else "RUNNING"

    def enlist(self, owner):
        """Enroll a trusted state owner before an unpublished mutation."""
        if self._mutation is not None:
            self._mutation.enlist(owner)

    def _before_reduction(self, handler, event):
        if self._mutation is None:
            return
        owner = getattr(handler, "__self__", None)
        if owner is None:
            return
        if self.context._systems.get(getattr(owner, "name", "")) is owner:
            for participant in owner.transaction_participants(event):
                self.enlist(participant)
        elif owner is self.context.async_queue or owner is self.context.actor_runtime or any(
            owner is app for app in self.context._apps.values()
        ):
            self.enlist(owner)

    def _begin_mutation(self):
        from .mutation import MutationScope

        if self._mutation is not None:
            raise RuntimeError("nested Kernel mutation scope")
        self._mutation = MutationScope(self)

    def _end_mutation(self, *, committed):
        scope = self._mutation
        if scope is None:
            return
        try:
            if committed:
                scope.finish()
            else:
                scope.abort()
        finally:
            self._mutation = None

    def _abandon_mutation(self):
        self.event_store.abandon()
        self.context.bus.abandon_commit()
        self._causal_working_ledger = None
        self._end_mutation(committed=False)

    @property
    def faulted(self) -> bool:
        return self._fault is not None

    @property
    def fault(self) -> dict[str, Any] | None:
        return deepcopy(self._fault)

    @property
    def replaying_events(self) -> bool:
        """Whether journal events are being reduced instead of newly produced."""
        return self._replaying_events

    def ensure_healthy(self) -> None:
        if self._fault is not None:
            raise WorldFaultedError(str(self._fault["incident_id"]))

    def _requires_causal_validation(self, event: Event) -> bool:
        role = self.context.bus.contracts.causal_role(event.type)
        causal_markers = CAUSAL_ENVELOPE_FIELDS[:-1]
        metadata_declared = any(
            bool(getattr(event, field_name)) for field_name in causal_markers
        )
        payload_declared = any(
            field_name in event.payload
            for field_name in (*causal_markers, "causal_derivation")
        )
        return (
            role == CAUSAL_ROLE_EXTERNAL_DRIVER_ONLY
            or metadata_declared
            or payload_declared
            or event.causal_derivation is not None
        )

    def _validate_causal_dispatch(self, event: Event) -> None:
        """Validate a causal occurrence before any domain reducer observes it."""
        if not self._requires_causal_validation(event):
            return
        if self._causal_working_ledger is None:
            raise CausalContractError(
                "causal events must be published through an active Kernel commit"
            )
        self._causal_working_ledger.append_committed(event)

    def causal_dispatch_ledger(self) -> RealizedCausalLedger:
        """Return the transaction-local ledger after the current event validates."""
        if self._causal_working_ledger is None:
            raise CausalContractError("causal dispatch ledger is not active")
        return self._causal_working_ledger

    def _begin_causal_transaction(self) -> None:
        if self._causal_working_ledger is not None:
            raise RuntimeError("nested causal ledger transaction")
        self._causal_working_ledger = self.realized_causal_ledger.clone()

    def _candidate_causal_ledger(
        self,
        rows: tuple[dict[str, Any], ...],
    ) -> RealizedCausalLedger:
        candidate = self.realized_causal_ledger.clone()
        for row in rows:
            event = Event(**deepcopy(row))
            if self._requires_causal_validation(event):
                candidate.append_committed(event)
        return candidate

    def _validate_causal_staging(self) -> RealizedCausalLedger:
        if self._causal_working_ledger is None:
            raise RuntimeError("causal ledger transaction not active")
        candidate = self._candidate_causal_ledger(self.event_store.staged_events())
        if candidate.digest() != self._causal_working_ledger.digest():
            raise CausalContractError(
                "causal dispatch index differs from EventStore staging"
            )
        return candidate

    def _commit_causal_transaction(
        self,
        candidate: RealizedCausalLedger,
    ) -> None:
        self.realized_causal_ledger.accept(candidate)
        self._causal_working_ledger = None

    def _scheduler_commit_delta(self, initial_ids, consumed=()):
        """Include schedules made by reducers as well as command planners.

        Replay suppresses reducer scheduling, so the journal must contain the
        complete committed queue delta, including explicit cancellations.
        """
        pending = self.scheduler.pending()
        final_ids = {item.schedule_id for item in pending}
        added = [
            item.as_dict() for item in pending if item.schedule_id not in initial_ids
        ]
        removed = tuple(dict.fromkeys([*consumed, *sorted(initial_ids - final_ids)]))
        return added, removed

    def fault_result(self, request_id: str = "") -> KernelResult:
        incident_id = str((self._fault or {}).get("incident_id", "unknown"))
        return KernelResult(
            False,
            {"message": "service temporarily unavailable", "reference": incident_id},
            request_id,
            "service_unavailable",
        )

    def mark_fault(
        self,
        code: str,
        phase: str,
        *,
        message: str = "",
        exc: BaseException | None = None,
        request_id: str = "",
        commands: tuple[CommandEnvelope, ...] = (),
        attempt_log_start: int | None = None,
        details: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Freeze this World and write one non-authoritative incident record."""
        with self._write_lock:
            if self._fault is not None:
                return deepcopy(self._fault)
            fault_message = message or (str(exc) if exc is not None else code)
            # Publish the complete minimal diagnostic before gathering/writing
            # the larger record. Read-only health checks cannot wait for this
            # write lock and must see a coherent fault throughout that interval.
            self._fault = {
                "incident_id": self.incidents.next_id,
                "code": code,
                "phase": phase,
                "message": fault_message,
            }
            attempt_events = []
            if attempt_log_start is not None:
                # EventBus.log is only a bounded diagnostics view. The active
                # transaction trace (or most recently completed trace for a
                # post-commit projection failure) is the correct evidence.
                attempt_events = [
                    event.to_dict() for event in self.context.bus.attempt_events()
                ]
            staged = attempt_events or list(self.event_store.staged_events())
            traceback_text = ""
            if exc is not None:
                traceback_text = "".join(
                    traceback.format_exception(type(exc), exc, exc.__traceback__)
                )
            diagnostic = {
                "kernel_status": "FAULTED",
                "pending_schedule_count": len(self.scheduler.pending()),
                "revision_count": len(self.unit_of_work.revisions),
                "bus_event_count": self.context.bus.attempt_event_count,
                "rng_state": deepcopy(self.context.rng.state()),
                **deepcopy(details or {}),
            }
            record = self.incidents.record(
                code=code,
                phase=phase,
                message=fault_message,
                world_sec=self.context.clock.seconds(),
                last_commit_seq=self.event_store.position,
                seed=int(self.context.rng.seed),
                request_id=request_id,
                commands=[command.as_dict() for command in commands],
                staged_events=staged,
                details=diagnostic,
                traceback_text=traceback_text,
                committed_journal=self.event_store.snapshot(),
            )
            self._fault = record
            self.event_store.abandon()
            self.context.bus.abandon_commit()
            self._causal_working_ledger = None
            return deepcopy(record)

    def fail_stop(self, code: str, phase: str, **kwargs) -> WorldFaultedError:
        record = self.mark_fault(code, phase, **kwargs)
        return WorldFaultedError(str(record["incident_id"]))

    def _plan_batch(
        self, commands: tuple[CommandEnvelope, ...]
    ) -> tuple[
        tuple[tuple[CommandEnvelope, CommandPlan, dict[str, int]], ...],
        dict[str, int],
        tuple[str, ...],
    ]:
        """Pure preflight; no World authority is mutated here."""
        revision_view = dict(self.unit_of_work.revisions)
        revision_updates: dict[str, int] = {}
        claimed: dict[str, str] = {}
        changed: list[str] = []
        planned: list[tuple[CommandEnvelope, CommandPlan, dict[str, int]]] = []
        for command in commands:
            self.unit_of_work.validate_revision(command, revision_view)
            plan = self.registry.plan(command)
            refs = self.unit_of_work.refs_for(command, plan)
            conflicts = sorted(ref for ref in refs if ref in claimed)
            if conflicts:
                raise CommandRejected(
                    "batch_authority_conflict",
                    "compound changes to one authority require one domain command: "
                    + ", ".join(conflicts),
                )
            for ref in refs:
                claimed[ref] = command.kind
                changed.append(ref)
            updates = self.unit_of_work.preview(command, plan, revision_view)
            revision_updates.update(updates)
            planned.append((command, plan, updates))
        return tuple(planned), revision_updates, tuple(changed)

    def query(self, request: KernelQuery, grant: KernelCapabilityGrant) -> KernelResult:
        with self._write_lock:
            if self.faulted:
                return self.fault_result(request.request_id)
            try:
                self._public_contract(
                    request.capability,
                    "query",
                    request.payload,
                    request.resource_ref,
                    grant,
                )
                result = self.projections.query(
                    consumer_id=request.source_app_id,
                    actor_id=request.actor_id,
                    capability=request.capability,
                    payload=request.payload,
                    resource_ref=request.resource_ref,
                    constraints=grant.constraints,
                    # A query may join multiple owners (storefront -> catalog ->
                    # inventory), or depend on opening hours. An entry-resource
                    # revision alone cannot describe that observation. This
                    # monotonic build-local watermark covers all committed state
                    # and world time; projection delay/expiry policy still applies.
                    truth_revision=sum(self.unit_of_work.revisions.values())
                    + self.event_store.position
                    + self.context.clock.seconds(),
                    loader=lambda: self.query_truth(
                        request.capability,
                        request.payload,
                        request.actor_id,
                        request.resource_ref,
                        grant.constraints,
                    ),
                )
                return KernelResult(True, result, request.request_id)
            except CommandRejected as exc:
                return KernelResult(
                    False,
                    {"message": str(exc)},
                    request.request_id,
                    exc.code,
                )
            except WorldFaultedError:
                return self.fault_result(request.request_id)
            except Exception as exc:
                self.mark_fault(
                    "query_exception",
                    "query",
                    exc=exc,
                    request_id=request.request_id,
                    details={
                        "capability": request.capability,
                        "source_app_id": request.source_app_id,
                    },
                )
                return self.fault_result(request.request_id)

    def query_truth(
        self,
        capability: str,
        payload: dict[str, Any],
        actor_ref: str,
        resource_ref: str = "",
        constraints: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Private engine truth port; never exposed to app clients."""
        with self._write_lock:
            self.ensure_healthy()
            try:
                return self.registry.query(
                    capability,
                    payload,
                    actor_ref,
                    resource_ref,
                    constraints or {},
                )
            except CommandRejected:
                raise
            except Exception as exc:
                raise self.fail_stop(
                    "query_truth_exception",
                    "query",
                    exc=exc,
                    details={"capability": capability},
                ) from exc

    def publish_external_event(self, event: Event) -> Event:
        """Atomically commit an event and every reducer cascade it causes."""
        bus = self.context.bus
        if bus.in_transaction or bus.is_dispatching:
            return bus.publish(event)
        before_commit = self.event_store.position
        result = self.execute_batch(
            (
                CommandEnvelope(
                    "kernel.publish_event",
                    {
                        "event_type": event.type,
                        "payload": dict(event.payload),
                        "source": event.source,
                        "category": event.category,
                        "engine_version": event.engine_version,
                        "schema_id": event.schema_id,
                        "audience": (
                            asdict(event.audience)
                            if event.audience is not None
                            else None
                        ),
                    },
                    source=event.source,
                    aggregate_ref=event.aggregate_ref,
                    correlation_id=event.correlation_id,
                ),
            )
        )
        if not result.ok:
            if self.faulted:
                raise WorldFaultedError(str(self._fault["incident_id"]))
            raise RuntimeError(
                f"external event rejected: {result.error_code}: "
                f"{result.result.get('message', '')}"
            )
        committed = self.event_store.tail(before_commit)
        if not committed or not committed[0].get("events"):
            raise RuntimeError("external event commit contained no events")
        # Return the authoritative committed root. This does not depend on the
        # bounded EventBus diagnostics view, which may have evicted old rows.
        return Event(**deepcopy(committed[0]["events"][0]))

    def apply(
        self,
        request: KernelIntentBatch,
        grants: tuple[KernelCapabilityGrant, ...],
    ) -> KernelResult:
        receipt_key = (
            f"{request.actor_id}:{request.source_app_id}:{request.idempotency_key}"
            if request.idempotency_key
            else ""
        )
        try:
            commands = self.command_envelopes(request, grants)
        except CommandRejected as exc:
            return KernelResult(
                False, {"message": str(exc)}, request.request_id, exc.code
            )
        return self.execute_batch(
            commands,
            request_id=request.request_id,
            receipt_key=receipt_key,
        )

    def admit(self, request, grants):
        try:
            commands = self.command_envelopes(request, grants)
        except CommandRejected as exc:
            return KernelResult(
                False, {"message": str(exc)}, request.request_id, exc.code
            )

        def admission(transaction):
            result = {}
            for command in commands:
                result.update(transaction.command(command))
            return result

        return self.execute_transaction(
            admission,
            request_id=request.request_id,
            receipt_key=(
                f"admission:{request.actor_id}:{request.source_app_id}:{request.idempotency_key}"
                if request.idempotency_key
                else ""
            ),
        )

    def resource_aliases(self, reference):
        return self.registry.resource_aliases(reference)

    def _public_contract(self, name, kind, payload, resource_ref, grant):
        from ..authoring.access import operation_resource_refs, allows_resources
        from ..authoring.contracts import capability
        from ..authoring.schema import AuthoringError

        try:
            contract = capability(name, kind=kind)
            contract.validate_input(payload)
            refs = operation_resource_refs(name, payload, resource_ref)
        except AuthoringError as exc:
            raise CommandRejected(exc.code, str(exc)) from exc
        except ValueError as exc:
            raise CommandRejected("invalid_resource_reference", str(exc)) from exc
        if not allows_resources(grant, name, refs, resolve=self.resource_aliases):
            raise CommandRejected(
                "capability_denied", "operation exceeds its complete resource scope"
            )
        return contract

    def command_envelopes(self, request, grants):
        if len(request.intents) != len(grants) or any(
            intent.instance_id for intent in request.intents
        ):
            raise ValueError(
                "canonical command envelopes require matching grants and no package target"
            )
        for intent, grant in zip(request.intents, grants):
            self._public_contract(
                intent.capability, "command", intent.payload, intent.resource_ref, grant
            )
        return tuple(
            CommandEnvelope(
                kind=intent.capability,
                payload=intent.payload,
                actor_ref=request.actor_id,
                source=f"app:{request.source_app_id}",
                aggregate_ref=intent.resource_ref,
                authorization=grant.constraints,
                command_id=intent.intent_id,
                idempotency_key=request.idempotency_key,
                correlation_id=request.request_id,
            )
            for intent, grant in zip(request.intents, grants)
        )

    def execute_batch(
        self,
        commands: tuple[CommandEnvelope, ...],
        *,
        request_id: str = "",
        receipt_key: str = "",
        consumed_schedule_ids: tuple[str, ...] = (),
        finalize=None,
    ) -> KernelResult:
        request_id = request_id or (commands[0].command_id if commands else "")
        if not commands:
            return KernelResult(
                False,
                {"message": "empty command batch"},
                request_id,
                "empty_batch",
            )

        with self._write_lock:
            if self.faulted:
                return self.fault_result(request_id)
            if receipt_key and receipt_key in self._receipts:
                return KernelResult(**deepcopy(self._receipts[receipt_key]))

            try:
                planned, revision_updates, changed = self._plan_batch(commands)
            except CommandRejected as exc:
                return KernelResult(
                    False,
                    {"message": str(exc)},
                    request_id,
                    exc.code,
                )
            except Exception as exc:
                self.mark_fault(
                    "planner_exception",
                    "planning",
                    exc=exc,
                    request_id=request_id,
                    commands=commands,
                )
                return self.fault_result(request_id)

            commit_id = request_id or new_identifier()
            attempt_log_start = len(self.context.bus.log)
            phase = "commit_begin"
            command_index = -1
            installed = False
            try:
                self._begin_mutation()
                commit_seq = self.event_store.begin(commit_id)
                self.context.bus.begin_commit(commit_id, commit_seq)
                self._begin_causal_transaction()
                initial_schedule_ids = {
                    item.schedule_id for item in self.scheduler.pending()
                }
                before_schedule_ids = set(initial_schedule_ids)
                for schedule_id in consumed_schedule_ids:
                    self.scheduler.cancel(schedule_id)

                merged_result: dict[str, Any] = {}
                scheduled_rows: list[dict[str, Any]] = []
                effect_rows: list[dict[str, Any]] = []
                phase = "event_application"
                for command_index, (command, plan, updates) in enumerate(planned):
                    refs = self.unit_of_work.refs_for(command, plan)
                    aggregate_ref = command.aggregate_ref or (refs[0] if refs else "")
                    aggregate_revision = updates.get(aggregate_ref)
                    for event in plan.events:
                        self.context.bus.publish(
                            replace(
                                event,
                                aggregate_ref=event.aggregate_ref or aggregate_ref,
                                aggregate_revision=(
                                    event.aggregate_revision
                                    if event.aggregate_revision is not None
                                    else aggregate_revision
                                ),
                                commit_id=commit_id,
                                commit_seq=commit_seq,
                                causation_id=event.causation_id or command.command_id,
                                correlation_id=event.correlation_id
                                or command.correlation_id,
                            )
                        )
                    for schedule in plan.schedules:
                        scheduled = self.scheduler.schedule(schedule)
                        if scheduled.schedule_id not in before_schedule_ids:
                            scheduled_rows.append(scheduled.as_dict())
                            before_schedule_ids.add(scheduled.schedule_id)
                    effect_rows.extend(asdict(effect) for effect in plan.effects)
                    merged_result.update(plan.result)

                revision = max(revision_updates.values(), default=None)
                result = KernelResult(
                    True,
                    merged_result,
                    request_id,
                    changed_refs=changed,
                    kernel_revision=revision,
                )
                if finalize is not None:
                    phase = "owner_state"
                    finalize(commit_seq, result)
                phase = "commit_validation"
                self.registry.check_commit_validators()
                phase = "causal_invariant_check"
                causal_candidate = self._validate_causal_staging()
                phase = "invariant_check"
                self.registry.check_invariants()
                receipt_record = None
                if receipt_key:
                    value = result.as_dict()
                    value["changed_refs"] = list(value["changed_refs"])
                    receipt_record = {"key": receipt_key, "value": deepcopy(value)}

                phase = "commit_prepare"
                scheduled_rows, committed_consumed_ids = self._scheduler_commit_delta(
                    initial_schedule_ids, consumed_schedule_ids
                )
                commit_candidate = self.event_store.prepare_commit(
                    schedules=scheduled_rows,
                    effects=effect_rows,
                    revision_updates=revision_updates,
                    receipt=receipt_record,
                    consumed_schedule_ids=committed_consumed_ids,
                    world_sec=self.context.clock.seconds(),
                )
                phase = "derived_event_index_install"
                commit = self.event_store.install(commit_candidate)
                installed = True
                self._commit_causal_transaction(causal_candidate)
                self.context.bus.end_commit()

                phase = "derived_kernel_state"
                self.unit_of_work.commit(commit["revision_updates"])
                self._install_receipt(commit["receipt"])
                self._install_outbox_effects(commit["effects"])
                self._end_mutation(committed=True)
            except Exception as exc:
                if (
                    isinstance(exc, CommandRejected)
                    and not installed
                    and not self.faulted
                ):
                    try:
                        self._abandon_mutation()
                        return KernelResult(
                            False, {"message": str(exc)}, request_id, exc.code
                        )
                    except Exception as abort_error:
                        exc = abort_error
                        phase = "transaction_abort"
                if isinstance(exc, CausalContractError):
                    code = "causal_invariant_violation"
                elif phase == "invariant_check":
                    code = "invariant_violation"
                else:
                    code = "commit_pipeline_exception"
                self.mark_fault(
                    code,
                    phase,
                    exc=exc,
                    request_id=request_id,
                    commands=commands,
                    attempt_log_start=attempt_log_start,
                    details={"command_index": command_index, "committed": installed},
                )
                self._end_mutation(committed=installed)
                return self.fault_result(request_id)
            except BaseException:
                if installed:
                    self._end_mutation(committed=True)
                else:
                    self._abandon_mutation()
                raise

            try:
                self.projections.on_committed_events(commit["events"])
            except Exception as exc:
                self.mark_fault(
                    "projection_commit_exception",
                    "projection",
                    exc=exc,
                    request_id=request_id,
                    commands=commands,
                    attempt_log_start=attempt_log_start,
                )
                return self.fault_result(request_id)
            return result

    def execute_transaction(
        self, callback, *, request_id: str = "", receipt_key: str = ""
    ) -> KernelResult:
        """Commit all steps or abandon their unpublished mutations.

        Business rejection aborts the candidate, including a rejection caught by
        the callback. Program defects are diagnosed separately. External effects
        must be emitted through the durable outbox, never performed by callbacks.
        """
        from .transaction import KernelTransaction
        from .component_faults import ComponentUnavailable

        request_id = request_id or new_identifier()
        with self._write_lock:
            if self.faulted:
                return self.fault_result(request_id)
            if receipt_key and receipt_key in self._receipts:
                return KernelResult(**deepcopy(self._receipts[receipt_key]))
            if self.context.bus.in_transaction:
                raise RuntimeError("nested interactive Kernel transaction")
            phase = "plugin_callback"
            transaction = None
            installed = False
            try:
                self._begin_mutation()
                commit_seq = self.event_store.begin(request_id)
                self.context.bus.begin_commit(request_id, commit_seq)
                self._begin_causal_transaction()
                transaction = KernelTransaction(self, request_id, commit_seq)
                output = callback(transaction)
                transaction.raise_if_failed()
                self.ensure_healthy()
                if output is None:
                    output = {}
                if not isinstance(output, dict):
                    raise TypeError("transaction output must be a JSON object")
                output = CommandPlan(result=output).result
                phase = "commit_validation"
                self.registry.check_commit_validators()
                phase = "invariant_check"
                causal_candidate = self._validate_causal_staging()
                self.registry.check_invariants()
                result = transaction.preview_result(output)
                receipt_record = None
                if receipt_key:
                    value = result.as_dict()
                    value["changed_refs"] = list(value["changed_refs"])
                    receipt_record = {"key": receipt_key, "value": deepcopy(value)}
                scheduled_rows, consumed_ids = self._scheduler_commit_delta(
                    transaction.initial_schedule_ids, transaction.consumed_schedule_ids
                )
                candidate = self.event_store.prepare_commit(
                    schedules=scheduled_rows,
                    effects=transaction.effect_rows,
                    revision_updates=transaction.revision_updates,
                    receipt=receipt_record,
                    consumed_schedule_ids=consumed_ids,
                    world_sec=self.context.clock.seconds(),
                )
                phase = "commit_install"
                commit = self.event_store.install(candidate)
                installed = True
                self._commit_causal_transaction(causal_candidate)
                self.context.bus.end_commit()
                self.unit_of_work.commit(commit["revision_updates"])
                self._install_receipt(commit["receipt"])
                self._install_outbox_effects(commit["effects"])
                self._end_mutation(committed=True)
                phase = "projection"
                self.projections.on_committed_events(commit["events"])
                return result
            except Exception as exc:
                if (
                    isinstance(exc, (CommandRejected, ComponentUnavailable))
                    and not installed
                    and not self.faulted
                ):
                    try:
                        self._abandon_mutation()
                        return KernelResult(
                            False,
                            exc.result(),
                            request_id,
                            exc.code,
                        )
                    except Exception as abort_error:
                        exc = abort_error
                        phase = "transaction_abort"
                self.mark_fault(
                    "plugin_transaction_exception",
                    phase,
                    exc=exc,
                    request_id=request_id,
                    commands=tuple(transaction.commands) if transaction else (),
                    details={
                        "committed": installed,
                        "write_started": transaction.write_started
                        if transaction
                        else False,
                    },
                )
                self._end_mutation(committed=installed)
                return self.fault_result(request_id)
            except BaseException:
                if installed:
                    self._end_mutation(committed=True)
                else:
                    self._abandon_mutation()
                raise

    @staticmethod
    def _validated_receipt(
        receipt: dict[str, Any],
    ) -> tuple[str, dict[str, Any]]:
        validation_commit = {
            "commit_id": "receipt-validation",
            "commit_seq": 0,
            "events": [],
            "schedules": [],
            "effects": [],
            "revision_updates": {},
            "receipt": receipt,
            "consumed_schedule_ids": [],
            "world_sec": 0,
        }
        candidate = KernelCommitCandidate.from_mapping(validation_commit)
        normalized = candidate.as_dict()["receipt"]
        assert normalized is not None
        return normalized["key"], normalized["value"]

    def _install_receipt(self, receipt: dict[str, Any] | None) -> None:
        if receipt is None:
            return
        key, value = self._validated_receipt(receipt)
        if key in self._receipts:
            raise RuntimeError(f"duplicate Kernel idempotency receipt: {key}")
        self._receipts[key] = value

    def _install_outbox_effects(self, effects: list[dict[str, Any]]) -> None:
        if not isinstance(effects, list):
            raise TypeError("Kernel outbox effects must be an array")
        for effect in effects:
            self.outbox.enqueue(EffectRequest(**deepcopy(effect)))

    def execute_scheduled(self, scheduled: ScheduledCommand) -> KernelResult:
        return self.execute_batch(
            (scheduled.command,),
            request_id=scheduled.command.command_id,
            consumed_schedule_ids=(scheduled.schedule_id,),
        )

    def run_due(self, now_sec: int) -> int:
        self.ensure_healthy()
        executed = 0
        while True:
            due = self.scheduler.due(now_sec)
            if not due:
                return executed
            for scheduled in due:
                result = self.execute_scheduled(scheduled)
                executed += 1
                if self.faulted:
                    raise WorldFaultedError(str(self._fault["incident_id"]))
                if not result.ok:
                    if result.error_code in self._FATAL_SCHEDULE_REJECTIONS:
                        raise self.fail_stop(
                            "scheduled_command_contract_violation",
                            "scheduler",
                            message=(
                                "engine-owned schedule referenced an unsupported "
                                f"command: {scheduled.command.kind}"
                            ),
                            commands=(scheduled.command,),
                            request_id=scheduled.command.command_id,
                            details={
                                "schedule_id": scheduled.schedule_id,
                                "error_code": result.error_code,
                            },
                        )
                    rejected = self.execute_batch(
                        (
                            CommandEnvelope(
                                "kernel.schedule.reject",
                                {
                                    "schedule_id": scheduled.schedule_id,
                                    "owner_system": scheduled.owner_system,
                                    "command_kind": scheduled.command.kind,
                                    "error_code": result.error_code,
                                    "message": result.result.get("message", ""),
                                },
                                source="kernel:scheduler",
                                aggregate_ref=f"schedule:{scheduled.schedule_id}",
                            ),
                        ),
                        consumed_schedule_ids=(scheduled.schedule_id,),
                    )
                    if not rejected.ok:
                        if self.faulted:
                            raise WorldFaultedError(str(self._fault["incident_id"]))
                        raise self.fail_stop(
                            "dead_letter_failure",
                            "scheduler",
                            message=(
                                "failed to dead-letter scheduled command "
                                f"{scheduled.schedule_id}"
                            ),
                            details={"schedule_id": scheduled.schedule_id},
                        )
                if executed >= self._MAX_DUE_PER_SETTLE:
                    raise self.fail_stop(
                        "scheduled_cascade_limit",
                        "scheduler",
                        message="scheduled command cascade exceeded safety limit",
                        details={"now_sec": now_sec, "executed": executed},
                    )

    def next_due_sec(self) -> int | None:
        self.ensure_healthy()
        values = [
            value
            for value in (
                self.scheduler.next_due_sec(),
                self.projections.next_due_sec(),
                self.outbox.next_due_sec(),
            )
            if value is not None
        ]
        return min(values) if values else None

    def deliver_due(self, now_sec: int) -> int:
        self.ensure_healthy()
        try:
            observations = self.projections.deliver_due(now_sec)
            effects = self.outbox.deliver_due(now_sec)
            return len(observations) + len(effects)
        except Exception as exc:
            raise self.fail_stop(
                "delivery_pipeline_exception",
                "delivery",
                exc=exc,
                details={"now_sec": now_sec},
            ) from exc

    def snapshot(self) -> dict[str, Any]:
        state = self.snapshot_metadata()
        state["event_store"] = self.event_store.snapshot()
        return state

    def snapshot_metadata(self) -> dict[str, Any]:
        """Snapshot derived Kernel state, excluding the append-only journal."""
        self.ensure_healthy()
        return {
            "schema_id": "lifeworld.kernel-runtime",
            "scheduler": self.scheduler.snapshot(),
            "unit_of_work": self.unit_of_work.snapshot(),
            "receipts": deepcopy(self._receipts),
            "outbox": self.outbox.snapshot(),
            "projections": self.projections.snapshot(),
            "causal": {
                "external_driver_graphs": [
                    graph.as_dict() for graph in self.external_driver_plans.graphs()
                ],
                "derived_sources": [
                    source.as_dict() for source in self.derived_causal_sources.sources()
                ],
                "realized_digest": self.realized_causal_ledger.digest(),
            },
            "event_offset": self.event_store.position,
        }

    def restore(self, state: dict[str, Any]) -> None:
        self.ensure_healthy()
        expected_fields = {
            "schema_id",
            "scheduler",
            "event_store",
            "unit_of_work",
            "receipts",
            "outbox",
            "projections",
            "causal",
            "event_offset",
        }
        if not isinstance(state, dict) or set(state) != expected_fields:
            raise ValueError("invalid kernel snapshot")
        if state["schema_id"] != "lifeworld.kernel-runtime":
            raise ValueError("unsupported kernel snapshot schema")
        causal = state["causal"]
        if not isinstance(causal, dict) or set(causal) != {
            "external_driver_graphs",
            "derived_sources",
            "realized_digest",
        }:
            raise ValueError("invalid kernel causal snapshot")
        graph_rows = causal["external_driver_graphs"]
        source_rows = causal["derived_sources"]
        if not isinstance(graph_rows, list) or not isinstance(source_rows, list):
            raise ValueError("kernel causal registries must be arrays")
        external_driver_plans = ExternalDriverPlanRegistry()
        graphs = tuple(
            CausalGraph.from_mapping(
                row,
                event_contracts=self.context.bus.contracts,
            )
            for row in graph_rows
        )
        if graphs:
            external_driver_plans.register_many(graphs)
        derived_sources = DerivedCausalSourceRegistry()
        for row in source_rows:
            derived_sources.register(DerivedCausalSource.from_mapping(row))
        candidate_store = EventStore()
        candidate_store.restore(state["event_store"])
        candidate_ledger = RealizedCausalLedger(
            external_driver_plans,
            derived_sources,
        )
        for row in candidate_store.events():
            event = Event(**deepcopy(row))
            if self._requires_causal_validation(event):
                candidate_ledger.append_committed(event)
        if causal["realized_digest"] != candidate_ledger.digest():
            raise ValueError("kernel causal snapshot digest mismatch")

        receipt_state = state["receipts"]
        if type(receipt_state) is not dict:
            raise ValueError("invalid Kernel receipt snapshot")
        validated_receipts: dict[str, dict[str, Any]] = {}
        for receipt_key, receipt_value in receipt_state.items():
            key, value = self._validated_receipt(
                {"key": receipt_key, "value": receipt_value}
            )
            validated_receipts[key] = value

        self.scheduler.restore(state["scheduler"])
        self.event_store.restore(state["event_store"])
        self.unit_of_work.restore(state["unit_of_work"])
        self._receipts = validated_receipts
        self.outbox.restore(state["outbox"])
        self.projections.restore(state["projections"])
        self.external_driver_plans = external_driver_plans
        self.derived_causal_sources = derived_sources
        self.realized_causal_ledger = candidate_ledger
        self._causal_working_ledger = None

    def replay_commits(
        self,
        commits: tuple[dict[str, Any], ...] | list[dict[str, Any]],
    ) -> None:
        """Rebuild derived participants from an already-durable commit tail.

        Replay never invokes external effect handlers and never rolls a durable
        record back. Any install failure faults this World instance; recovery
        must discard it and retry from the checkpoint in a fresh process image.
        """
        self.ensure_healthy()
        if not isinstance(commits, (tuple, list)):
            raise self.fail_stop(
                "journal_tail_contract_violation",
                "replay_preflight",
                message="journal tail must be an array of Kernel commits",
            )
        base_seq = self.event_store.position + 1
        previous_world_sec = self.context.clock.seconds()
        seen_commit_ids = {str(row["commit_id"]) for row in self.event_store.commits()}
        candidates: list[KernelCommitCandidate] = []
        for offset, row in enumerate(commits):
            try:
                candidate = KernelCommitCandidate.from_mapping(row)
            except (KernelCommitContractError, TypeError, ValueError) as exc:
                raise self.fail_stop(
                    "journal_tail_contract_violation",
                    "replay_preflight",
                    exc=exc,
                ) from exc
            expected_seq = base_seq + offset
            if candidate.commit_seq != expected_seq:
                raise self.fail_stop(
                    "journal_tail_gap",
                    "replay_preflight",
                    message=(
                        f"non-contiguous event tail: expected {expected_seq}, "
                        f"got {candidate.commit_seq}"
                    ),
                    details={
                        "expected_commit_seq": expected_seq,
                        "actual_commit_seq": candidate.commit_seq,
                    },
                )
            try:
                if candidate.commit_id in seen_commit_ids:
                    raise KernelCommitContractError(
                        "Kernel commit_id is duplicated across recovery history"
                    )
                if candidate.world_sec < previous_world_sec:
                    raise KernelCommitContractError(
                        "Kernel commit world_sec moved backwards during recovery"
                    )
            except KernelCommitContractError as exc:
                raise self.fail_stop(
                    "journal_tail_contract_violation",
                    "replay_preflight",
                    exc=exc,
                ) from exc
            seen_commit_ids.add(candidate.commit_id)
            previous_world_sec = candidate.world_sec
            candidates.append(candidate)

        for source_candidate in candidates:
            source_commit = source_candidate.as_dict()
            commit_id = source_candidate.commit_id
            actual = source_candidate.commit_seq
            world_sec = source_candidate.world_sec
            attempt_log_start = len(self.context.bus.log)
            with self._write_lock:
                try:
                    self.context.clock.rebase(world_sec)
                    commit_seq = self.event_store.begin(commit_id)
                    self.context.bus.begin_commit(commit_id, commit_seq)
                    self._begin_causal_transaction()
                    for schedule_id in source_commit["consumed_schedule_ids"]:
                        self.scheduler.cancel(schedule_id)
                    for row in source_commit["schedules"]:
                        self.scheduler.replay_add(deepcopy(row))
                    self.scheduler.begin_replay()
                    self._replaying_events = True
                    try:
                        for row in source_commit["events"]:
                            event = Event(**deepcopy(row))
                            self.context.clock.rebase(event.at_sec)
                            self.context.bus.dispatch_existing(event)
                    finally:
                        self._replaying_events = False
                        self.scheduler.end_replay()
                    self.context.clock.rebase(world_sec)
                    self.registry.check_commit_validators()
                    causal_candidate = self._validate_causal_staging()
                    self.registry.check_invariants()
                    revision_updates = {
                        str(ref): int(revision)
                        for ref, revision in source_commit["revision_updates"].items()
                    }
                    receipt = deepcopy(source_commit["receipt"])
                    prepared = self.event_store.prepare_commit(
                        schedules=deepcopy(source_commit["schedules"]),
                        effects=deepcopy(source_commit["effects"]),
                        revision_updates=revision_updates,
                        receipt=receipt,
                        consumed_schedule_ids=tuple(
                            source_commit["consumed_schedule_ids"]
                        ),
                        world_sec=world_sec,
                    )
                    if prepared.as_dict() != source_commit:
                        raise KernelCommitContractError(
                            "replayed reductions differ from the durable commit"
                        )
                    committed = self.event_store.install(prepared)
                    self._commit_causal_transaction(causal_candidate)
                    self.context.bus.end_commit()
                    self.unit_of_work.commit(revision_updates)
                    self._install_receipt(receipt)
                    self._install_outbox_effects(source_commit["effects"])
                except Exception as exc:
                    if isinstance(exc, WorldFaultedError):
                        raise
                    code = (
                        "causal_invariant_violation"
                        if isinstance(exc, CausalContractError)
                        else "replay_exception"
                    )
                    raise self.fail_stop(
                        code,
                        "replay_install",
                        exc=exc,
                        request_id=commit_id,
                        attempt_log_start=attempt_log_start,
                        details={"source_commit_seq": actual},
                    ) from exc
            try:
                self.projections.on_committed_events(committed["events"])
            except Exception as exc:
                raise self.fail_stop(
                    "replay_projection_exception",
                    "replay_projection",
                    exc=exc,
                    request_id=commit_id,
                    attempt_log_start=attempt_log_start,
                    details={"source_commit_seq": actual},
                ) from exc

    def _project_external_event(self, event: Event) -> None:
        if not event.commit_id:
            self.projections.on_committed_events([event.to_dict()])

    def _publish_event_plan(self, command: CommandEnvelope) -> CommandPlan:
        event_type = str(command.payload.get("event_type", "")).strip()
        payload = command.payload.get("payload", {})
        if not event_type or not isinstance(payload, dict):
            raise CommandRejected(
                "invalid_event", "event_type and object payload are required"
            )
        category = str(command.payload.get("category", CATEGORY_SYSTEM))
        source = str(command.payload.get("source", command.source))
        audience = command.payload.get("audience")
        try:
            event = Event(
                event_type,
                dict(payload),
                source,
                category,
                engine_version=str(
                    command.payload.get("engine_version", ENGINE_VERSION)
                ),
                schema_id=str(command.payload.get("schema_id", "")),
                audience=audience,
            )
            event = self.context.bus.contracts.normalize(event)
        except (EventContractError, TypeError, ValueError) as exc:
            raise CommandRejected("invalid_event_contract", str(exc)) from exc
        return CommandPlan(
            result={
                "published": event_type,
                "schema_id": event.schema_id,
            },
            events=(event,),
        )

    def _reject_scheduled_plan(self, command: CommandEnvelope) -> CommandPlan:
        payload = command.payload
        schedule_id = str(payload.get("schedule_id", "")).strip()
        if not schedule_id:
            raise CommandRejected(
                "invalid_schedule_rejection", "schedule_id is required"
            )
        return CommandPlan(
            result={"schedule_id": schedule_id, "status": "dead_lettered"},
            events=(
                Event(
                    "ScheduledCommandRejected",
                    dict(payload),
                    command.source,
                    CATEGORY_SYSTEM,
                ),
            ),
            changed_refs=(f"schedule:{schedule_id}",),
        )

    def _query_event_chain(
        self,
        payload: dict[str, Any],
        actor_ref: str,
        resource_ref: str,
        constraints: dict[str, Any],
    ) -> dict[str, Any]:
        del actor_ref, resource_ref, constraints
        chain_id = str(payload.get("causal_chain_id", ""))
        return {"events": list(self.event_store.causal_chain(chain_id))}
