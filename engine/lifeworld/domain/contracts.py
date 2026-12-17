"""Multi-party contracts backed by the generic Commitment lifecycle."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import replace
from typing import Any

from ..core.base_system import BaseSystem
from ..core.events import CATEGORY_SYSTEM, Event
from ..kernel import CommandPlan, CommandRejected


from .life_records import CONTRACT


class ContractSystem(BaseSystem):
    name = "contracts"
    business_records = (CONTRACT,)

    def __init__(self, ctx):
        super().__init__(ctx)
        self.contracts: dict[str, dict[str, Any]] = {}
        self.business_reference_resolvers = {
            CONTRACT.record_type: lambda key: self.get(key) is not None
        }

    def register(self):
        for event_type, handler in (
            ("ContractCreated", self._on_created),
            ("ContractSigned", self._on_signed),
            ("ContractMilestoneCompleted", self._on_milestone),
            ("ContractClosed", self._on_closed),
        ):
            self.ctx.bus.subscribe(
                event_type, handler, subscriber_name=self.name, priority=10
            )
        registry = self.ctx.kernel.registry
        registry.register_command("contract.create", self._plan_create)
        registry.register_command("contract.terms.propose", self._plan_terms)
        registry.register_command("contract.sign", self._plan_sign)
        registry.register_command("contract.milestone.complete", self._plan_milestone)
        registry.register_command("contract.close", self._plan_close)
        registry.register_query("contract.read", self._query_read)
        registry.register_query("contract.list", self._query_list)

    def get(self, contract_id):
        return deepcopy(self.contracts.get(contract_id))

    def _plan_terms(self, command):
        from .signed_terms import validate_command

        validate_command(command)
        return self._plan_create(
            replace(command, payload={**command.payload, "milestones": []})
        )

    def _plan_create(self, command):
        from ..authoring.contracts import capability

        if command.kind == "contract.create":
            try:
                capability(command.kind).validate_input(command.payload)
            except ValueError as exc:
                raise CommandRejected("invalid_contract", str(exc)) from exc
        payload = command.payload
        parties = list(dict.fromkeys(payload.get("parties") or []))
        if command.actor_ref not in parties or len(parties) < 2:
            raise CommandRejected(
                "invalid_contract", "at least two parties including actor required"
            )
        contract_id = str(
            payload.get("contract_id") or f"contract-{command.command_id[:12]}"
        )
        if contract_id in self.contracts:
            raise CommandRejected(
                "contract_id_conflict", "contract identity already exists"
            )
        from .signed_terms import validate_terms

        validate_terms(
            str(payload.get("kind", "service")), payload.get("terms") or {}, parties
        )
        milestones = deepcopy(list(payload.get("milestones") or []))
        from .payments import PaymentSystem

        for milestone in milestones:
            for field, default in (
                ("payer_ref", parties[0]),
                ("payee_ref", parties[1]),
                ("acceptor_ref", milestone.get("payer_ref", parties[0])),
            ):
                milestone[field] = milestone.get(field, default)
                if milestone[field] not in parties:
                    raise CommandRejected(
                        "invalid_contract",
                        "milestone roles must be actual contractual parties",
                    )
            if milestone["payer_ref"] == milestone["payee_ref"]:
                raise CommandRejected(
                    "invalid_contract", "milestone payer and payee must differ"
                )
            milestone["amount"] = PaymentSystem._money(milestone.get("amount", 0))
            milestone["preconditions"] = list(milestone.get("preconditions", []))
        if milestones and not self.ctx.has_system("commitments"):
            raise CommandRejected(
                "invalid_contract", "milestones require the shared obligation owner"
            )
        value = {
            "contract_id": contract_id,
            "owner_ref": command.actor_ref,
            "kind": str(payload.get("kind", "service")),
            "title": str(payload.get("title", "服务合同")),
            "parties": parties,
            "terms": dict(payload.get("terms") or {}),
            "milestones": milestones,
        }
        events = [Event("ContractCreated", value, command.source, CATEGORY_SYSTEM)]
        events.extend(
            Event(
                "ContractSignatureRequested",
                dict(contract_id=contract_id, party_ref=party, kind=value["kind"]),
                source="system:contracts",
            )
            for party in parties
            if party != command.actor_ref
        )
        changed_refs = [f"contract:{contract_id}"]
        if self.ctx.has_system("commitments") and milestones:
            obligations = []
            for index, milestone in enumerate(milestones):
                milestone_id = str(
                    milestone.get("milestone_id") or f"milestone-{index + 1}"
                )
                payer = str(milestone.get("payer_ref") or parties[0])
                payee = str(
                    milestone.get("payee_ref")
                    or next(value for value in parties if value != payer)
                )
                obligations.append(
                    {
                        "obligation_id": milestone_id,
                        "kind": str(milestone.get("kind", "milestone")),
                        "obligor_ref": payer,
                        "obligee_ref": payee,
                        "due_sec": int(
                            milestone.get(
                                "due_sec", self.ctx.clock.seconds() + 365 * 86400
                            )
                        ),
                        "description": str(milestone.get("title", milestone_id)),
                        "preconditions": milestone["preconditions"],
                        "evidence_requirements": list(
                            milestone.get("evidence_requirements") or []
                        ),
                        "resource_claim": {
                            "amount": milestone.get("amount", 0),
                            "currency": milestone.get("currency", "CNY"),
                        },
                        "breach_policy": dict(milestone.get("breach_policy") or {}),
                        "remedies": list(
                            milestone.get("remedies")
                            or ["cure", "refund", "compensation"]
                        ),
                    }
                )
            obligations = self.ctx.get_system("commitments").normalize_obligations(
                obligations
            )
            commitment_id = f"contract:{contract_id}"
            events.append(
                Event(
                    "CommitmentCreated",
                    {
                        "commitment_id": commitment_id,
                        "kind": "contract",
                        "title": value["title"],
                        "participants": parties,
                        "accepted_by": [],
                        "obligations": obligations,
                        "evidence": [],
                        "linked_refs": [f"contract:{contract_id}"],
                        "status": "draft",
                    },
                    command.source,
                    CATEGORY_SYSTEM,
                )
            )
            changed_refs.append(f"commitment:{commitment_id}")
        return CommandPlan(
            {"contract_id": contract_id, "status": "pending_signature"},
            tuple(events),
            changed_refs=tuple(changed_refs),
        )

    def _plan_sign(self, command):
        contract_id = str(command.payload.get("contract_id", ""))
        contract = self.contracts.get(contract_id)
        if not contract or command.actor_ref not in contract["parties"]:
            raise CommandRejected("contract_not_found", "contract unavailable")
        if command.actor_ref in contract["signatures"]:
            return CommandPlan(
                {"contract_id": contract_id, "status": contract["status"]}
            )
        if contract["status"] != "pending_signature":
            raise CommandRejected(
                "contract_unavailable", "only a pending contract can be signed"
            )
        active = len(contract["signatures"]) + 1 == len(contract["parties"])
        events = [
            Event(
                "ContractSigned",
                {"contract_id": contract_id, "party_ref": command.actor_ref},
                command.source,
                CATEGORY_SYSTEM,
            )
        ]
        changed_refs = [f"contract:{contract_id}"]
        schedules = ()
        commitment_id = f"contract:{contract_id}"
        if (
            active
            and self.ctx.has_system("commitments")
            and commitment_id in self.ctx.get_system("commitments").commitments
        ):
            commitments = self.ctx.get_system("commitments")
            commitment = commitments.commitments[commitment_id]
            events.append(
                Event(
                    "CommitmentActivated",
                    {
                        "commitment_id": commitment_id,
                        "accepted_by": list(contract["parties"]),
                    },
                    command.source,
                    CATEGORY_SYSTEM,
                )
            )
            schedules = commitments._deadline_schedules(
                commitment_id, commitment["obligations"]
            )
            changed_refs.append(f"commitment:{commitment_id}")
        return CommandPlan(
            {
                "contract_id": contract_id,
                "status": "active" if active else "pending_signature",
            },
            tuple(events),
            schedules,
            changed_refs=tuple(changed_refs),
        )

    def _plan_milestone(self, command):
        payload = command.payload
        contract_id = str(payload.get("contract_id", ""))
        contract = self.contracts.get(contract_id)
        milestone_id = str(payload.get("milestone_id", ""))
        if (
            not contract
            or contract["status"] != "active"
            or command.actor_ref not in contract["parties"]
        ):
            raise CommandRejected("contract_unavailable", "active contract required")
        milestone = next(
            (
                row
                for row in contract["milestones"]
                if str(row.get("milestone_id")) == milestone_id
            ),
            None,
        )
        if not milestone or milestone.get("status") == "completed":
            raise CommandRejected("milestone_unavailable", "milestone unavailable")
        acceptor = str(
            milestone.get("acceptor_ref")
            or milestone.get("payer_ref")
            or contract["parties"][0]
        )
        if command.actor_ref != acceptor:
            raise CommandRejected(
                "contract_acceptor_required",
                "only the agreed acceptor may confirm a milestone",
            )
        events = [
            Event(
                "ContractMilestoneCompleted",
                {"contract_id": contract_id, "milestone_id": milestone_id},
                command.source,
                CATEGORY_SYSTEM,
            )
        ]
        changed_refs = [f"contract:{contract_id}"]
        commitment_id = f"contract:{contract_id}"
        if (
            self.ctx.has_system("commitments")
            and commitment_id in self.ctx.get_system("commitments").commitments
        ):
            evidence = self.ctx.get_system("commitments").verify_obligation(
                commitment_id, milestone_id, list(payload.get("evidence") or [])
            )
            events.append(
                Event(
                    "CommitmentObligationSatisfied",
                    {
                        "commitment_id": commitment_id,
                        "obligation_id": milestone_id,
                        "evidence": evidence,
                    },
                    command.source,
                    CATEGORY_SYSTEM,
                )
            )
            changed_refs.append(f"commitment:{commitment_id}")
        amount = float(milestone.get("amount", 0))
        payer = str(milestone.get("payer_ref") or contract["parties"][0])
        if amount > 0 and payer != command.actor_ref:
            raise CommandRejected(
                "contract_payer_required",
                "only the payer may authorize milestone payment",
            )
        if amount > 0:
            payment = self.ctx.get_system("payments").billing_book.transfer(
                replace(
                    command,
                    kind="payment.transfer",
                    payload=dict(
                        amount=milestone["amount"],
                        payer_ref=payer,
                        payee_ref=milestone["payee_ref"],
                        currency=milestone.get("currency", "CNY"),
                        ref=f"{contract_id}:{milestone_id}",
                    ),
                )
            )
            events.extend(payment.events)
            changed_refs.extend(payment.changed_refs)
        return CommandPlan(
            {
                "contract_id": contract_id,
                "milestone_id": milestone_id,
                "status": "completed",
                "amount": amount,
            },
            tuple(events),
            changed_refs=tuple(changed_refs),
        )

    def _plan_close(self, command):
        contract_id = str(command.payload.get("contract_id", ""))
        contract = self.contracts.get(contract_id)
        if (
            not contract
            or command.actor_ref not in contract["parties"]
            or contract["status"] != "active"
            or contract["kind"] in {"loan", "employment", "rental", "metered_service"}
            or any(row.get("status") != "completed" for row in contract["milestones"])
        ):
            raise CommandRejected(
                "contract_not_closable", "all milestones must be completed"
            )
        return CommandPlan(
            {"contract_id": contract_id, "status": "closed"},
            (
                Event(
                    "ContractClosed",
                    {"contract_id": contract_id},
                    command.source,
                    CATEGORY_SYSTEM,
                ),
            ),
            changed_refs=(f"contract:{contract_id}",),
        )

    def _on_created(self, event):
        self.contracts[event.payload["contract_id"]] = {
            **deepcopy(event.payload),
            "status": "pending_signature",
            "signatures": [],
            "created_at": self.ctx.clock.iso(),
        }
        for milestone in self.contracts[event.payload["contract_id"]]["milestones"]:
            milestone.setdefault("status", "pending")

    def _on_signed(self, event):
        key = event.payload["contract_id"]
        contract = deepcopy(self.contracts[key])
        self.contracts[key] = contract
        contract["signatures"].append(event.payload["party_ref"])
        contract["status"] = (
            "active"
            if len(contract["signatures"]) == len(contract["parties"])
            else "pending_signature"
        )

    def _on_milestone(self, event):
        key = event.payload["contract_id"]
        contract = deepcopy(self.contracts[key])
        self.contracts[key] = contract
        next(
            row
            for row in contract["milestones"]
            if str(row.get("milestone_id")) == event.payload["milestone_id"]
        )["status"] = "completed"

    def _on_closed(self, event):
        key = event.payload["contract_id"]
        self.contracts[key] = {**self.contracts[key], "status": "closed"}

    @staticmethod
    def _visible(contract, actor):
        return actor in contract["parties"]

    def _query_read(self, payload, actor_ref, resource_ref, constraints):
        del resource_ref, constraints
        value = self.contracts.get(str(payload.get("contract_id", "")))
        return {
            "contract": (
                deepcopy(value) if value and self._visible(value, actor_ref) else None
            )
        }

    def _query_list(self, payload, actor_ref, resource_ref, constraints):
        del payload, resource_ref, constraints
        return {
            "contracts": [
                deepcopy(value)
                for value in self.contracts.values()
                if self._visible(value, actor_ref)
            ]
        }



    def snapshot(self):
        return {"contracts": deepcopy(self.contracts)}

    def restore(self, state):
        self.contracts = deepcopy(state.get("contracts", {}))
