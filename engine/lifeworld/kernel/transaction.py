"""Interactive single-writer transactions using the canonical domain planners.

A step sees the reductions from previous steps. Nothing reaches the durable
journal or observers until the enclosing Kernel transaction commits.
"""

from copy import deepcopy
from dataclasses import asdict, replace

from .commands import CommandEnvelope, ScheduleRequest


class KernelTransaction:
    def __init__(self, kernel, commit_id, commit_seq):
        self.kernel = kernel
        self.commit_id, self.commit_seq = commit_id, commit_seq
        self.commands = []
        self.phase = "callback"
        self.write_started = False
        self.failure = None
        self.revision_view = dict(kernel.unit_of_work.revisions)
        self.revision_updates = {}
        self.changed = []
        self.scheduled_rows = []
        self.effect_rows = []
        self.consumed_schedule_ids = []
        self._schedule_ids = {item.schedule_id for item in kernel.scheduler.pending()}
        self.initial_schedule_ids = set(self._schedule_ids)

    def preview_result(self, output):
        """Validated result used by owners staged in this same commit."""
        from .commands import CommandPlan
        from ..apps.kernel_protocol import KernelResult

        if not isinstance(output, dict):
            raise TypeError("transaction output must be a JSON object")
        value = CommandPlan(result=output).result
        return KernelResult(
            True,
            deepcopy(value),
            self.commit_id,
            changed_refs=tuple(self.changed),
            kernel_revision=max(self.revision_updates.values(), default=None),
        )

    def command(self, command: CommandEnvelope) -> dict:
        self.kernel.ensure_healthy()
        self.raise_if_failed()
        self.commands.append(command)
        try:
            return self._command(command)
        except Exception as error:
            self.failure = error
            raise

    def raise_if_failed(self):
        if self.failure is not None:
            raise self.failure

    def _command(self, command: CommandEnvelope) -> dict:
        kernel = self.kernel
        kernel.unit_of_work.validate_revision(command, self.revision_view)
        self.phase = "planning"
        plan = kernel.registry.plan(command)
        updates = kernel.unit_of_work.preview(command, plan, self.revision_view)
        self.revision_updates.update(updates)
        refs = kernel.unit_of_work.refs_for(command, plan)
        self.changed.extend(ref for ref in refs if ref not in self.changed)
        aggregate_ref = command.aggregate_ref or (refs[0] if refs else "")
        self.write_started = True
        self.phase = "event_application"
        for event in plan.events:
            kernel.context.bus.publish(
                replace(
                    event,
                    aggregate_ref=event.aggregate_ref or aggregate_ref,
                    aggregate_revision=(
                        event.aggregate_revision
                        if event.aggregate_revision is not None
                        else updates.get(aggregate_ref)
                    ),
                    commit_id=self.commit_id,
                    commit_seq=self.commit_seq,
                    causation_id=event.causation_id or command.command_id,
                    correlation_id=event.correlation_id or command.correlation_id,
                )
            )
        for schedule in plan.schedules:
            self.schedule(schedule)
        self.effect_rows.extend(asdict(effect) for effect in plan.effects)
        self.phase = "callback"
        return deepcopy(plan.result)

    def schedule(self, request: ScheduleRequest):
        self.kernel.ensure_healthy()
        self.raise_if_failed()
        self.write_started = True
        try:
            scheduled = self.kernel.scheduler.schedule(request)
        except Exception as error:
            self.failure = error
            raise
        if scheduled.schedule_id not in self._schedule_ids:
            self.scheduled_rows.append(scheduled.as_dict())
            self._schedule_ids.add(scheduled.schedule_id)
        return scheduled

    def cancel_schedule(self, schedule_id: str):
        self.kernel.ensure_healthy()
        self.raise_if_failed()
        self.write_started = True
        try:
            self.kernel.scheduler.cancel(schedule_id)
        except Exception as error:
            self.failure = error
            raise
        # A timer replaced in its creation transaction was never durable.
        created = any(row["schedule_id"] == schedule_id for row in self.scheduled_rows)
        self.scheduled_rows = [
            row for row in self.scheduled_rows if row["schedule_id"] != schedule_id
        ]
        if not created and schedule_id not in self.consumed_schedule_ids:
            self.consumed_schedule_ids.append(schedule_id)
