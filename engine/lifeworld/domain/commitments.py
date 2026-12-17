"""Cross-domain obligations, deadlines, breach policies, evidence, and remedies."""

from __future__ import annotations

from copy import deepcopy
from typing import Any

from ..core.base_system import BaseSystem
from ..core.events import CATEGORY_SYSTEM, Event
from ..kernel import CommandEnvelope, CommandPlan, CommandRejected, ScheduleRequest


class CommitmentSystem(BaseSystem):
    name = "commitments"

    def __init__(self, ctx):
        super().__init__(ctx)
        self.commitments: dict[str, dict[str, Any]] = {}

    def register(self) -> None:
        for event_type, handler in (
            ("CommitmentCreated", self._on_created),
            ("CommitmentAccepted", self._on_accepted),
            ("CommitmentActivated", self._on_activated),
            ("CommitmentObligationSatisfied", self._on_satisfied),
            ("CommitmentBreached", self._on_breached),
            ("CommitmentRemedied", self._on_remedied),
            ("CommitmentCancelled", self._on_cancelled),
        ):
            self.ctx.bus.subscribe(
                event_type, handler, subscriber_name=self.name, priority=6
            )
        registry = self.ctx.kernel.registry
        registry.register_command("commitment.create", self._plan_create)
        registry.register_command("commitment.activate", self._plan_activate)
        registry.register_command("commitment.accept", self._plan_accept)
        registry.register_command("commitment.obligation.satisfy", self._plan_satisfy)
        registry.register_command("commitment.deadline.evaluate", self._plan_evaluate)
        registry.register_command("commitment.remedy", self._plan_remedy)
        registry.register_command("commitment.cancel", self._plan_cancel)
        registry.register_query("commitment.read", self._query_read)
        registry.register_query("commitment.list", self._query_list)
        registry.register_invariant("commitment_lifecycle", self._check_invariants)
        registry.register_commit_validator(
            "commitment_payment_evidence", self._check_payment_evidence
        )

    def normalize_obligations(self, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        values = []
        seen = set()
        for index, row in enumerate(rows):
            obligation_id = str(row.get("obligation_id") or f"obligation-{index + 1}")
            if obligation_id in seen:
                raise CommandRejected("invalid_commitment", "duplicate obligation id")
            seen.add(obligation_id)
            obligor = str(row.get("obligor_ref", ""))
            obligee = str(row.get("obligee_ref", ""))
            due_sec = int(row.get("due_sec", 0))
            if not obligor or not obligee or due_sec < 0:
                raise CommandRejected(
                    "invalid_commitment", "obligation parties and deadline required"
                )
            values.append(
                {
                    "obligation_id": obligation_id,
                    "kind": str(row.get("kind", "perform")),
                    "obligor_ref": obligor,
                    "obligee_ref": obligee,
                    "due_sec": due_sec,
                    "description": str(row.get("description", "")),
                    "preconditions": list(row.get("preconditions") or []),
                    "evidence_requirements": self.ctx.kernel.registry.evidence.requirements(
                        list(row.get("evidence_requirements") or [])
                    ),
                    "resource_claim": dict(row.get("resource_claim") or {}),
                    "breach_policy": dict(row.get("breach_policy") or {}),
                    "remedies": list(row.get("remedies") or []),
                    "status": "pending",
                    "evidence": [],
                }
            )
        if not values:
            raise CommandRejected(
                "invalid_commitment", "at least one obligation required"
            )
        by_id = {row["obligation_id"]: row for row in values}
        visiting, checked = set(), set()

        def visit(key):
            if key not in by_id or key in visiting:
                raise CommandRejected(
                    "invalid_commitment", "unknown or cyclic obligation dependency"
                )
            if key in checked:
                return
            visiting.add(key)
            for dependency in by_id[key]["preconditions"]:
                if type(dependency) is not str:
                    raise CommandRejected(
                        "invalid_commitment", "dependency must name an obligation"
                    )
                visit(dependency)
            visiting.remove(key)
            checked.add(key)

        for key in by_id:
            visit(key)
        return values

    def verify_obligation(self, commitment_id, obligation_id, references):
        value = self.commitments.get(commitment_id)
        if not value:
            raise CommandRejected("commitment_not_found", "commitment unavailable")
        obligation = self._obligation(value, {"obligation_id": obligation_id})
        if value["status"] not in {"active", "breached"} or obligation[
            "status"
        ] not in {"pending", "breached"}:
            raise CommandRejected("obligation_state", "obligation cannot be satisfied")
        by_id = {row["obligation_id"]: row for row in value["obligations"]}
        if any(
            by_id[key]["status"] not in {"satisfied", "remedied"}
            for key in obligation["preconditions"]
        ):
            raise CommandRejected(
                "obligation_dependency", "a preceding obligation is unresolved"
            )
        return self.ctx.kernel.registry.evidence.verify(
            obligation["evidence_requirements"],
            references,
            at_sec=self.ctx.clock.seconds(),
        )

    def _deadline_schedules(
        self, commitment_id: str, obligations: list[dict[str, Any]]
    ):
        return tuple(
            ScheduleRequest(
                max(self.ctx.clock.seconds(), int(obligation["due_sec"])),
                CommandEnvelope(
                    "commitment.deadline.evaluate",
                    {
                        "commitment_id": commitment_id,
                        "obligation_id": obligation["obligation_id"],
                    },
                    source="system:commitments",
                    aggregate_ref=f"commitment:{commitment_id}",
                ),
                self.name,
                priority=70,
                dedupe_key=f"commitment-deadline:{commitment_id}:{obligation['obligation_id']}",
            )
            for obligation in obligations
        )

    def _plan_create(self, command):
        payload = command.payload
        commitment_id = str(
            payload.get("commitment_id") or f"commitment-{command.command_id[:12]}"
        )
        if commitment_id in self.commitments:
            raise CommandRejected(
                "commitment_id_conflict", "commitment identity already exists"
            )
        participants = list(
            dict.fromkeys(
                str(value) for value in payload.get("participants", []) if str(value)
            )
        )
        obligations = self.normalize_obligations(list(payload.get("obligations") or []))
        involved = set(participants)
        for obligation in obligations:
            involved.update((obligation["obligor_ref"], obligation["obligee_ref"]))
        if command.actor_ref not in involved and not command.source.startswith(
            "system:"
        ):
            raise CommandRejected("commitment_forbidden", "actor must be a participant")
        accepted = [command.actor_ref]
        if command.source.startswith(
            (
                "system:persona-package.",
                "system:organization-package.",
                "system:world-data.",
            )
        ):
            accepted = sorted(involved)
        if payload.get("activate", True) and set(accepted) != involved:
            raise CommandRejected(
                "commitment_acceptance_required",
                "all participants must accept before activation",
            )
        value = {
            "accepted_by": accepted,
            "commitment_id": commitment_id,
            "kind": str(payload.get("kind", "agreement")),
            "title": str(payload.get("title", "约定")),
            "participants": sorted(involved),
            "obligations": obligations,
            "evidence": list(payload.get("evidence") or []),
            "linked_refs": list(payload.get("linked_refs") or []),
            "status": "active" if payload.get("activate", True) else "draft",
        }
        schedules = (
            self._deadline_schedules(commitment_id, obligations)
            if value["status"] == "active"
            else ()
        )
        return CommandPlan(
            {"commitment_id": commitment_id, "status": value["status"]},
            (Event("CommitmentCreated", value, command.source, CATEGORY_SYSTEM),),
            schedules,
            changed_refs=(f"commitment:{commitment_id}",),
        )

    @staticmethod
    def _require_independent_lifecycle(value):
        if value["kind"] == "contract" and any(
            ref.startswith("contract:") for ref in value["linked_refs"]
        ):
            raise CommandRejected(
                "contract_lifecycle_required",
                "use the linked contract's lifecycle owner",
            )

    def _plan_accept(self, command):
        value = self._get(command)
        self._require_independent_lifecycle(value)
        if value["status"] != "draft" or command.actor_ref not in value["participants"]:
            raise CommandRejected(
                "commitment_forbidden", "only a participant may accept a draft"
            )
        if command.actor_ref in value["accepted_by"]:
            return CommandPlan(
                {"commitment_id": value["commitment_id"], "status": "accepted"}
            )
        return CommandPlan(
            {"commitment_id": value["commitment_id"], "status": "accepted"},
            (
                Event(
                    "CommitmentAccepted",
                    {
                        "commitment_id": value["commitment_id"],
                        "actor_ref": command.actor_ref,
                    },
                    command.source,
                    CATEGORY_SYSTEM,
                ),
            ),
            changed_refs=("commitment:" + value["commitment_id"],),
        )

    def _plan_activate(self, command):
        commitment = self._get(command)
        self._require_independent_lifecycle(commitment)
        if command.actor_ref not in commitment["participants"] or set(
            commitment["accepted_by"]
        ) != set(commitment["participants"]):
            raise CommandRejected(
                "commitment_acceptance_required",
                "all participants must accept before activation",
            )
        if commitment["status"] != "draft":
            raise CommandRejected("commitment_state", "only a draft can be activated")
        return CommandPlan(
            {"commitment_id": commitment["commitment_id"], "status": "active"},
            (
                Event(
                    "CommitmentActivated",
                    {
                        "commitment_id": commitment["commitment_id"],
                        "accepted_by": commitment["accepted_by"],
                    },
                    command.source,
                    CATEGORY_SYSTEM,
                ),
            ),
            self._deadline_schedules(
                commitment["commitment_id"], commitment["obligations"]
            ),
            changed_refs=(f"commitment:{commitment['commitment_id']}",),
        )

    def _plan_satisfy(self, command):
        commitment = self._get(command)
        if commitment["kind"] == "contract" and any(
            ref.startswith("contract:") for ref in commitment["linked_refs"]
        ):
            raise CommandRejected(
                "contract_milestone_required",
                "contract acceptance must use the contract owner",
            )
        obligation = self._obligation(commitment, command.payload)
        if commitment["status"] not in {"active", "breached"} or obligation[
            "status"
        ] not in {"pending", "breached"}:
            raise CommandRejected("obligation_state", "obligation cannot be satisfied")
        if command.actor_ref != obligation["obligee_ref"]:
            raise CommandRejected(
                "commitment_forbidden", "the beneficiary must confirm performance"
            )
        evidence = self.verify_obligation(
            commitment["commitment_id"],
            obligation["obligation_id"],
            list(command.payload.get("evidence") or []),
        )
        self._check_payment_evidence(evidence)
        return CommandPlan(
            {
                "commitment_id": commitment["commitment_id"],
                "obligation_id": obligation["obligation_id"],
                "status": "satisfied",
            },
            (
                Event(
                    "CommitmentObligationSatisfied",
                    {
                        "commitment_id": commitment["commitment_id"],
                        "obligation_id": obligation["obligation_id"],
                        "evidence": evidence,
                    },
                    command.source,
                    CATEGORY_SYSTEM,
                ),
            ),
            changed_refs=(f"commitment:{commitment['commitment_id']}",),
        )

    def _plan_evaluate(self, command):
        commitment = self._get(command)
        obligation = self._obligation(commitment, command.payload)
        if (
            commitment["status"] not in {"active", "breached"}
            or obligation["status"] != "pending"
        ):
            return CommandPlan({"status": obligation["status"]})
        if self.ctx.clock.seconds() < int(obligation["due_sec"]):
            raise CommandRejected(
                "deadline_not_due", "obligation deadline has not arrived"
            )
        policy = obligation["breach_policy"]
        payload = {
            "commitment_id": commitment["commitment_id"],
            "obligation_id": obligation["obligation_id"],
            "policy": deepcopy(policy),
            "remedies": deepcopy(obligation["remedies"]),
            "user": obligation["obligee_ref"],
        }
        return CommandPlan(
            {"status": "breached", **payload},
            (Event("CommitmentBreached", payload, command.source, CATEGORY_SYSTEM),),
            changed_refs=(f"commitment:{commitment['commitment_id']}",),
        )

    def _plan_remedy(self, command):
        commitment = self._get(command)
        self._require_independent_lifecycle(commitment)
        obligation = self._obligation(commitment, command.payload)
        if obligation["status"] != "breached":
            raise CommandRejected("obligation_state", "only a breach can be remedied")
        if command.actor_ref != obligation["obligee_ref"]:
            raise CommandRejected(
                "commitment_forbidden", "the beneficiary must accept the remedy"
            )
        remedy = str(command.payload.get("remedy", "")).strip()
        allowed = {
            str(value.get("kind", value)) if isinstance(value, dict) else str(value)
            for value in obligation["remedies"]
        }
        if not remedy or remedy not in allowed:
            raise CommandRejected(
                "invalid_remedy", "remedy is not allowed by the commitment"
            )
        requirements = next(
            (
                row.get("evidence_requirements", [])
                for row in obligation["remedies"]
                if isinstance(row, dict) and row.get("kind") == remedy
            ),
            [],
        )
        monetary = remedy in {"refund", "compensation"}
        if monetary and (
            not requirements
            or any(
                row["kind"] != "payment"
                or row["subject_ref"] != obligation["obligee_ref"]
                or row["claims"].get("direction") != "provider_to_resident"
                or row["claims"].get("status") != "posted"
                or type(row["claims"].get("amount")) not in {int, float}
                or row["claims"]["amount"] <= 0
                for row in requirements
            )
        ):
            raise CommandRejected(
                "remedy_evidence_required",
                "monetary remedy requires verified settlement evidence",
            )
        evidence = self.ctx.kernel.registry.evidence.verify(
            requirements,
            list(command.payload.get("evidence") or []),
            at_sec=self.ctx.clock.seconds(),
        )
        self._check_payment_evidence(evidence)
        return CommandPlan(
            {"status": "remedied", "remedy": remedy},
            (
                Event(
                    "CommitmentRemedied",
                    {
                        "commitment_id": commitment["commitment_id"],
                        "obligation_id": obligation["obligation_id"],
                        "remedy": remedy,
                        "evidence": evidence,
                    },
                    command.source,
                    CATEGORY_SYSTEM,
                ),
            ),
            changed_refs=(f"commitment:{commitment['commitment_id']}",),
        )

    def _plan_cancel(self, command):
        commitment = self._get(command)
        self._require_independent_lifecycle(commitment)
        if command.actor_ref not in commitment[
            "participants"
        ] and not command.source.startswith("system:"):
            raise CommandRejected("commitment_forbidden", "actor is not a participant")
        if commitment["status"] != "draft" and any(
            row["obligee_ref"] != command.actor_ref for row in commitment["obligations"]
        ):
            raise CommandRejected(
                "commitment_forbidden",
                "a debtor cannot cancel another party's entitlement",
            )
        if commitment["status"] in {"fulfilled", "cancelled"}:
            raise CommandRejected("commitment_state", "commitment cannot be cancelled")
        return CommandPlan(
            {"status": "cancelled"},
            (
                Event(
                    "CommitmentCancelled",
                    {
                        "commitment_id": commitment["commitment_id"],
                        "reason": str(command.payload.get("reason", "")),
                    },
                    command.source,
                    CATEGORY_SYSTEM,
                ),
            ),
            changed_refs=(f"commitment:{commitment['commitment_id']}",),
        )

    def _get(self, command):
        commitment_id = str(command.payload.get("commitment_id", ""))
        value = self.commitments.get(commitment_id)
        if value is None:
            raise CommandRejected("commitment_not_found", "commitment unavailable")
        return value

    @staticmethod
    def _obligation(commitment, payload):
        obligation_id = str(payload.get("obligation_id", ""))
        value = next(
            (
                row
                for row in commitment["obligations"]
                if row["obligation_id"] == obligation_id
            ),
            None,
        )
        if value is None:
            raise CommandRejected("obligation_not_found", "obligation unavailable")
        return value

    def _on_created(self, event):
        value = {
            **deepcopy(event.payload),
            "created_at_sec": event.at_sec,
            "history": [{"status": event.payload["status"], "at_sec": event.at_sec}],
        }
        for obligation in value["obligations"]:
            obligation.setdefault("status", "pending")
            obligation.setdefault("evidence", [])
            obligation.setdefault("preconditions", [])
            obligation.setdefault("evidence_requirements", [])
            obligation.setdefault("resource_claim", {})
            obligation.setdefault("breach_policy", {})
            obligation.setdefault("remedies", [])
        self.commitments[event.payload["commitment_id"]] = value

    def _on_accepted(self, event):
        value = self.commitments[event.payload["commitment_id"]]
        actor = event.payload["actor_ref"]
        if (
            value["status"] != "draft"
            or actor not in value["participants"]
            or actor in value["accepted_by"]
        ):
            raise ValueError("invalid commitment acceptance")
        value["accepted_by"].append(actor)
        value["history"].append(
            {"status": "accepted", "actor_ref": actor, "at_sec": event.at_sec}
        )

    def _on_activated(self, event):
        value = self.commitments[event.payload["commitment_id"]]
        if set(event.payload["accepted_by"]) != set(value["participants"]):
            raise ValueError("activation requires all participants")
        value["accepted_by"] = list(event.payload["accepted_by"])
        value["status"] = "active"
        value["history"].append({"status": "active", "at_sec": event.at_sec})

    def _on_satisfied(self, event):
        value = self.commitments[event.payload["commitment_id"]]
        obligation = self._obligation(value, event.payload)
        obligation["status"] = "satisfied"
        obligation["evidence"] = deepcopy(event.payload.get("evidence", []))
        if all(
            row["status"] in {"satisfied", "remedied"} for row in value["obligations"]
        ):
            value["status"] = "fulfilled"
        value["history"].append(
            {
                "status": obligation["status"],
                "obligation_id": obligation["obligation_id"],
                "at_sec": event.at_sec,
            }
        )

    def _on_breached(self, event):
        value = self.commitments[event.payload["commitment_id"]]
        self._obligation(value, event.payload)["status"] = "breached"
        value["status"] = "breached"
        value["history"].append(
            {
                "status": "breached",
                "obligation_id": event.payload["obligation_id"],
                "at_sec": event.at_sec,
            }
        )

    def _on_remedied(self, event):
        value = self.commitments[event.payload["commitment_id"]]
        obligation = self._obligation(value, event.payload)
        obligation["status"] = "remedied"
        obligation["remedy_evidence"] = deepcopy(event.payload["evidence"])
        if all(
            row["status"] in {"satisfied", "remedied"} for row in value["obligations"]
        ):
            value["status"] = "fulfilled"
        else:
            value["status"] = "active"
        value["history"].append(
            {
                "status": "remedied",
                "obligation_id": event.payload["obligation_id"],
                "remedy": event.payload["remedy"],
                "at_sec": event.at_sec,
            }
        )

    def _on_cancelled(self, event):
        value = self.commitments[event.payload["commitment_id"]]
        value["status"] = "cancelled"
        value["history"].append(
            {
                "status": "cancelled",
                "at_sec": event.at_sec,
                "reason": event.payload.get("reason", ""),
            }
        )

    def _visible(self, value, actor_ref):
        return actor_ref in value["participants"]

    def _query_read(self, payload, actor_ref, resource_ref, constraints):
        del resource_ref, constraints
        value = self.commitments.get(str(payload.get("commitment_id", "")))
        return {
            "commitment": deepcopy(value)
            if value and self._visible(value, actor_ref)
            else None
        }

    def _query_list(self, payload, actor_ref, resource_ref, constraints):
        del resource_ref, constraints
        status = str(payload.get("status", ""))
        return {
            "commitments": [
                deepcopy(value)
                for value in self.commitments.values()
                if self._visible(value, actor_ref)
                and (not status or value["status"] == status)
            ]
        }

    def _check_payment_evidence(self, proposed=()):
        # Refuse already-consumed settlement evidence during planning. The
        # commit validator also catches conflicting claims within one batch.
        claims = set()
        for value in self.commitments.values():
            for obligation in value["obligations"]:
                for receipt in (
                    *obligation["evidence"],
                    *obligation.get("remedy_evidence", []),
                ):
                    if isinstance(receipt, dict) and receipt.get("kind") == "payment":
                        key = receipt["ref"]
                        if key in claims:
                            raise CommandRejected(
                                "payment_evidence_reused",
                                "one settlement cannot discharge multiple obligations",
                            )
                        claims.add(key)
        for receipt in proposed:
            if receipt.get("kind") == "payment":
                if receipt["ref"] in claims:
                    raise CommandRejected(
                        "payment_evidence_reused",
                        "one settlement cannot discharge multiple obligations",
                    )
                claims.add(receipt["ref"])

    def _check_invariants(self):
        for value in self.commitments.values():
            statuses = {row["status"] for row in value["obligations"]}
            if value["status"] == "fulfilled" and not statuses.issubset(
                {"satisfied", "remedied"}
            ):
                raise ValueError(
                    f"fulfilled commitment has open obligations: {value['commitment_id']}"
                )
            if value["status"] == "breached" and "breached" not in statuses:
                raise ValueError(
                    f"breached commitment has no breached obligation: {value['commitment_id']}"
                )

    def snapshot(self):
        return {"commitments": deepcopy(self.commitments)}

    def restore(self, state):
        rows = state["commitments"]
        for key, value in rows.items():
            if (
                value["commitment_id"] != key
                or "accepted_by" not in value
                or not set(value["accepted_by"]).issubset(value["participants"])
            ):
                raise ValueError(
                    "current commitment snapshot requires explicit participant acceptance"
                )
            if value["status"] not in {"draft", "cancelled"} and set(
                value["accepted_by"]
            ) != set(value["participants"]):
                raise ValueError(
                    "active commitment requires all participant acceptances"
                )
        self.commitments = deepcopy(rows)
