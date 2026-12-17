"""Actual employment, separate from a signed offer and from salary payment."""

from copy import deepcopy
from ..core.events import Event
from ..kernel import CommandEnvelope, CommandPlan, CommandRejected, ScheduleRequest
from .signed_terms import signed_terms, validate_command, require_party


class EmploymentMixin:
    def register_employment(self):
        registry = self.ctx.kernel.registry
        registry.register_command("workforce.employment.start", self._start_employment)
        registry.register_command("workforce.employment.end", self._end_employment)
        registry.register_command(
            "workforce.employment.expire", self._expire_employment
        )
        registry.register_query("workforce.employment.read", self._read_employment)
        for name in ("EmploymentStarted", "EmploymentEnded"):
            self.ctx.bus.subscribe(
                name, self._reduce_employment, subscriber_name="workforce", priority=10
            )

    def _start_employment(self, command):
        validate_command(command)
        p = command.payload
        t = signed_terms(self.ctx, p["contract_id"], "employment")
        require_party(command, t["organization_ref"])
        now = self.ctx.clock.seconds()
        if not t["starts_at_sec"] <= now < t["ends_at_sec"]:
            raise CommandRejected(
                "terms_state", "actual employment must begin inside its signed interval"
            )
        if p["employment_id"] in self.employments or any(
            row["contract_id"] == p["contract_id"] for row in self.employments.values()
        ):
            raise CommandRejected("terms_conflict", "one employment per contract")
        schedule_id = "salary:" + p["employment_id"]
        payment = self.ctx.get_system("payments").billing_book.plan_signed_schedule(
            command,
            p["contract_id"],
            "employment",
            dict(
                schedule_id=schedule_id,
                debtor_ref=t["organization_ref"],
                creditor_ref=t["worker_ref"],
                amount=t["salary_cents"] / 100,
                currency=t["currency"],
                description=t["role"] + " 薪酬",
                recurrence=t["salary_recurrence"],
                grace_sec=t["grace_sec"],
            ),
        )
        row = dict(
            **p,
            worker_ref=t["worker_ref"],
            organization_ref=t["organization_ref"],
            role=t["role"],
            place_id=t["place_id"],
            start_date=self.ctx.clock.iso_at(now),
            end_date="",
            employment_type="contractual",
            attributes={},
            status="active",
            salary_schedule_id=schedule_id,
            started_at_sec=now,
            ended_at_sec=None,
            agreed_end_sec=t["ends_at_sec"],
            history=[],
        )
        end = ScheduleRequest(
            t["ends_at_sec"],
            CommandEnvelope(
                "workforce.employment.expire",
                dict(employment_id=p["employment_id"]),
                source="system:workforce",
            ),
            "workforce",
            9,
            "employment-end:" + p["employment_id"],
        )
        return CommandPlan(
            dict(employment_id=p["employment_id"], status="active"),
            (
                *payment.events,
                Event(
                    "EmploymentStarted", dict(employment=row), source="system:workforce"
                ),
            ),
            (*payment.schedules, end),
            changed_refs=(*payment.changed_refs, "employment:" + p["employment_id"]),
        )

    def _end_employment(self, command):
        validate_command(command)
        row = self.employments.get(command.payload["employment_id"])
        if not row:
            raise CommandRejected("terms_not_found", "known employment required")
        require_party(command, row["worker_ref"], row["organization_ref"])
        # This records actual cessation, not a judicial conclusion on its legality.
        return self._employment_end_plan(command, row, command.payload["reason"])

    def _expire_employment(self, command):
        row = self.employments[command.payload["employment_id"]]
        if (
            command.source != "system:workforce"
            or self.ctx.clock.seconds() < row["agreed_end_sec"]
        ):
            raise CommandRejected(
                "terms_forbidden", "only the agreed endpoint can expire employment"
            )
        return self._employment_end_plan(command, row, "agreed term ended")

    def _employment_end_plan(self, command, row, reason):
        if row["status"] == "ended":
            return CommandPlan(dict(employment_id=row["employment_id"], status="ended"))
        plans = []
        if row["salary_schedule_id"]:
            billing = self.ctx.get_system("payments").billing_book
            plans.append(billing.plan_end_performance(row["salary_schedule_id"]))
        return CommandPlan(
            dict(employment_id=row["employment_id"], status="ended"),
            tuple(event for plan in plans for event in plan.events)
            + (
                Event(
                    "EmploymentEnded",
                    dict(
                        employment_id=row["employment_id"],
                        reason=reason,
                        at_sec=self.ctx.clock.seconds(),
                    ),
                    source="system:workforce",
                ),
            ),
            changed_refs=tuple(ref for plan in plans for ref in plan.changed_refs)
            + ("employment:" + row["employment_id"],),
        )

    def _read_employment(self, payload, actor_ref, resource_ref, constraints):
        row = self.employments.get(payload["employment_id"])
        return {
            "employment": deepcopy(row)
            if row and actor_ref in (row["worker_ref"], row["organization_ref"])
            else None
        }

    def _reduce_employment(self, event):
        if event.type == "EmploymentStarted":
            row = deepcopy(event.payload["employment"])
        else:
            row = deepcopy(self.employments[event.payload["employment_id"]])
            row.update(
                status="ended",
                ended_at_sec=event.payload["at_sec"],
                end_date=self.ctx.clock.iso_at(event.payload["at_sec"]),
            )
            row["history"].append(deepcopy(event.payload))
        self.employments[row["employment_id"]] = row
