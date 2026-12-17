"""Independent operational causes; each affected owner reduces its own ledger."""

from copy import deepcopy
import json

from ..core.events import CATEGORY_SYSTEM, Event
from ..kernel import CommandEnvelope, CommandPlan, CommandRejected, ScheduleRequest

from ..core.operational_contracts import INTERRUPTION_OWNERS


class OperationalInterruptionMixin:
    def register_interruptions(self):
        self.interruptions = {}
        command, event, _, _ = INTERRUPTION_OWNERS[self.name]
        registry = self.ctx.kernel.registry
        registry.register_command(
            f"{command}.interruption.declare", self._plan_interruption
        )
        registry.register_command(
            f"{command}.interruption.clear", self._plan_clear_interruption
        )
        registry.register_command(
            f"{command}.interruption.boundary", self._plan_interruption_boundary
        )
        for suffix, handler in (
            ("Declared", self._on_interruption),
            ("Cleared", self._on_interruption_cleared),
            ("Boundary", self._on_interruption_boundary),
        ):
            self.ctx.bus.subscribe(
                f"{event}Interruption{suffix}",
                handler,
                subscriber_name=self.name,
                priority=5,
            )

    @staticmethod
    def _interruption_key(entity_id, root_cause_id):
        return json.dumps([entity_id, root_cause_id], ensure_ascii=False)

    def _interruption_owner(self, entity_id):
        _, _, collection, owner_field = INTERRUPTION_OWNERS[self.name]
        row = getattr(self, collection).get(entity_id)
        if not row:
            raise CommandRejected(
                "interruption_entity_unknown", "known affected entity required"
            )
        return row[owner_field]

    def _validate_interruption(self, command):
        from ..authoring.contracts import capability

        try:
            capability(command.kind, kind="command").validate_input(command.payload)
        except ValueError as exc:
            raise CommandRejected("invalid_interruption", str(exc)) from exc
        p = command.payload
        owner = self._interruption_owner(p["entity_id"])
        if command.actor_ref != owner:
            raise CommandRejected(
                "interruption_forbidden",
                "affected entity's controlling principal must authorize this change",
            )
        return owner

    def _plan_interruption(self, command):
        owner = self._validate_interruption(command)
        p = command.payload
        now = self.ctx.clock.seconds()
        if (
            p["start_sec"] < now
            or p["end_sec"] is not None
            and p["end_sec"] <= p["start_sec"]
        ):
            raise CommandRejected(
                "invalid_interruption", "nonempty present or future interval required"
            )
        previous = self.interruptions.get(
            self._interruption_key(p["entity_id"], p["root_cause_id"])
        )
        revision = previous["revision"] + 1 if previous else 1
        value = {**deepcopy(p), "owner_ref": owner, "revision": revision}
        prefix, event, _, _ = INTERRUPTION_OWNERS[self.name]
        schedules = []
        for phase, at in (("start", p["start_sec"]), ("end", p["end_sec"])):
            if at is not None and at > now:
                schedules.append(
                    ScheduleRequest(
                        at,
                        CommandEnvelope(
                            f"{prefix}.interruption.boundary",
                            dict(
                                entity_id=p["entity_id"],
                                root_cause_id=p["root_cause_id"],
                                revision=revision,
                                phase=phase,
                                at_sec=at,
                            ),
                            source=f"system:{self.name}",
                            aggregate_ref=f"{prefix}:{p['entity_id']}",
                        ),
                        self.name,
                        3,
                        f"interruption:{self.name}:{self._interruption_key(p['entity_id'], p['root_cause_id'])}:{revision}:{phase}",
                    )
                )
        return CommandPlan(
            dict(
                entity_id=p["entity_id"],
                root_cause_id=p["root_cause_id"],
                revision=revision,
                status="declared",
            ),
            (
                Event(
                    f"{event}InterruptionDeclared",
                    value,
                    command.source,
                    CATEGORY_SYSTEM,
                ),
            ),
            tuple(schedules),
            changed_refs=(f"{prefix}:{p['entity_id']}",),
        )

    def _plan_clear_interruption(self, command):
        owner = self._validate_interruption(command)
        p = command.payload
        row = self.interruptions.get(
            self._interruption_key(p["entity_id"], p["root_cause_id"])
        )
        if not row:
            raise CommandRejected(
                "interruption_not_found", "unknown root cause cannot be cleared"
            )
        result = dict(
            entity_id=p["entity_id"],
            root_cause_id=p["root_cause_id"],
            revision=row["revision"],
            status="cleared",
        )
        if row["cleared_at_sec"] is not None:
            return CommandPlan(result)
        prefix, event, _, _ = INTERRUPTION_OWNERS[self.name]
        value = {
            **p,
            "owner_ref": owner,
            "revision": row["revision"],
            "at_sec": self.ctx.clock.seconds(),
        }
        return CommandPlan(
            result,
            (
                Event(
                    f"{event}InterruptionCleared",
                    value,
                    command.source,
                    CATEGORY_SYSTEM,
                ),
            ),
            changed_refs=(f"{prefix}:{p['entity_id']}",),
        )

    def _plan_interruption_boundary(self, command):
        p = command.payload
        row = self.interruptions.get(
            self._interruption_key(p["entity_id"], p["root_cause_id"])
        )
        if (
            not row
            or row["revision"] != p["revision"]
            or row["cleared_at_sec"] is not None
        ):
            return CommandPlan({"status": "superseded"})
        if (
            p["phase"] not in {"start", "end"}
            or row[f"{p['phase']}_sec"] != p["at_sec"]
            or self.ctx.clock.seconds() < p["at_sec"]
        ):
            raise CommandRejected(
                "interruption_boundary_invalid",
                "boundary differs from its declared interval",
            )
        _, event, _, _ = INTERRUPTION_OWNERS[self.name]
        return CommandPlan(
            {"status": p["phase"]},
            (
                Event(
                    f"{event}InterruptionBoundary",
                    {**p, "owner_ref": row["owner_ref"]},
                    command.source,
                    CATEGORY_SYSTEM,
                ),
            ),
        )

    def interruptions_during(self, entity_id, start_sec, end_sec):
        rows = []
        for row in self.interruptions.values():
            if row["entity_id"] != entity_id:
                continue
            ends = [v for v in (row["end_sec"], row["cleared_at_sec"]) if v is not None]
            until = min(ends) if ends else None
            if (
                row["start_sec"] < end_sec
                and (until is None or start_sec < until)
                and (until is None or row["start_sec"] < until)
            ):
                rows.append(deepcopy(row))
        return rows

    def operational_available(self, entity_id, start_sec, end_sec):
        return not self.interruptions_during(entity_id, start_sec, end_sec)

    def _on_interruption(self, event):
        p = event.payload
        key = self._interruption_key(p["entity_id"], p["root_cause_id"])
        previous = self.interruptions.get(key)
        if self._interruption_owner(p["entity_id"]) != p["owner_ref"] or p[
            "revision"
        ] != (previous["revision"] + 1 if previous else 1):
            raise ValueError("interruption owner or revision mismatch")
        history = deepcopy(previous["history"]) if previous else []
        history.append({**deepcopy(p), "declared_at_sec": event.at_sec})
        self.interruptions[key] = {
            **deepcopy(p),
            "cleared_at_sec": None,
            "history": history,
        }

    def _on_interruption_cleared(self, event):
        p = event.payload
        row = self.interruptions[
            self._interruption_key(p["entity_id"], p["root_cause_id"])
        ]
        if row["revision"] != p["revision"] or row["owner_ref"] != p["owner_ref"]:
            raise ValueError("interruption clearing identity mismatch")
        row["cleared_at_sec"] = p["at_sec"]
        row["history"].append({"action": "cleared", "at_sec": p["at_sec"]})

    def _on_interruption_boundary(self, event):
        p = event.payload
        row = self.interruptions[
            self._interruption_key(p["entity_id"], p["root_cause_id"])
        ]
        if row["revision"] != p["revision"] or row["owner_ref"] != p["owner_ref"]:
            raise ValueError("interruption boundary identity mismatch")
