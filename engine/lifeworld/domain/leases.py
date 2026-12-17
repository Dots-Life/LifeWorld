"""Leases coordinate title, possession, agreed rent and refundable cash deposits.

Rights remain in Assets, bills and deposit movements remain in Payments. A
handover or return records both parties' confirmation; no damage award is inferred.
"""

from copy import deepcopy
from dataclasses import replace
from ..core.events import Event
from ..kernel import CommandPlan, CommandRejected
from .signed_terms import signed_terms, validate_command, require_party


class LeaseBook:
    name = "assets"

    def __init__(self, owner):
        self.owner, self.ctx = owner, owner.ctx
        self.leases = {}
        self._by_grant = {}

    def register(self):
        registry = self.ctx.kernel.registry
        for suffix, method in (
            ("start", self.start),
            ("handover", self.handover),
            ("return", self.return_home),
            ("deposit.pay", self.pay_deposit),
            ("deposit.refund", self.refund_deposit),
        ):
            registry.register_command("asset.lease." + suffix, method)
        registry.register_query("asset.lease.read", self.read)
        for name in (
            "LeaseStarted",
            "LeaseHandoverConfirmed",
            "LeaseReturnConfirmed",
            "LeaseDepositLinked",
        ):
            self.ctx.bus.subscribe(
                name, self.reduce, subscriber_name="assets", priority=10
            )
        registry.register_invariant("lease_linked_facts", self.check)

    def event(self, name, **payload):
        return Event(name, deepcopy(payload), source="system:assets")

    def start(self, command):
        validate_command(command)
        p = command.payload
        terms = signed_terms(self.ctx, p["contract_id"], "rental")
        require_party(command, terms["landlord_ref"])
        if p["lease_id"] in self.leases or any(
            row["contract_id"] == p["contract_id"] for row in self.leases.values()
        ):
            raise CommandRejected(
                "terms_conflict", "one lease per signed rental contract"
            )
        grant_id = "lease:" + p["lease_id"]
        right = self.owner._grant_right(
            replace(
                command,
                kind="asset.right.grant",
                payload=dict(
                    grant_id=grant_id,
                    asset_id=terms["asset_id"],
                    grantee_ref=terms["tenant_ref"],
                    rights=["use", "access"],
                    start_sec=terms["starts_at_sec"],
                    end_sec=terms["ends_at_sec"],
                    exclusive=True,
                    revocable=False,
                    contract_ref=p["contract_id"],
                ),
            )
        )
        schedule_id = "rent:" + p["lease_id"]
        billing = self.ctx.get_system("payments").billing_book
        schedule = billing.plan_signed_schedule(
            command,
            p["contract_id"],
            "rental",
            dict(
                schedule_id=schedule_id,
                debtor_ref=terms["tenant_ref"],
                creditor_ref=terms["landlord_ref"],
                amount=terms["rent_cents"] / 100,
                currency=terms["currency"],
                description="租金 " + terms["asset_id"],
                recurrence=terms["rent_recurrence"],
                grace_sec=terms["grace_sec"],
            ),
        )
        row = dict(
            **p,
            terms=terms,
            grant_id=grant_id,
            rent_schedule_id=schedule_id,
            deposit_ref="",
            handover={},
            returns={},
            history=[],
            status="awaiting_handover",
        )
        return CommandPlan(
            dict(lease_id=p["lease_id"], status="awaiting_handover"),
            (*right.events, *schedule.events, self.event("LeaseStarted", lease=row)),
            schedule.schedules,
            changed_refs=(
                *right.changed_refs,
                *schedule.changed_refs,
                "lease:" + p["lease_id"],
            ),
        )

    def get(self, command):
        validate_command(command)
        row = self.leases.get(command.payload["lease_id"])
        if not row:
            raise CommandRejected("terms_not_found", "known lease required")
        require_party(command, row["terms"]["tenant_ref"], row["terms"]["landlord_ref"])
        return row

    def deposit(self, row):
        if not row["deposit_ref"]:
            return dict(paid_cents=0, refunded_cents=0, held_cents=0)
        transfer = self.ctx.get_system("payments").billing_book.transfers[
            row["deposit_ref"]
        ]
        paid, refunded = (
            round(transfer["amount"] * 100),
            round(transfer["refunded"] * 100),
        )
        return dict(
            paid_cents=paid, refunded_cents=refunded, held_cents=paid - refunded
        )

    @staticmethod
    def confirmed(confirmations, terms):
        parties = (terms["tenant_ref"], terms["landlord_ref"])
        return (
            all(party in confirmations for party in parties)
            and len({confirmations[party]["condition"] for party in parties}) == 1
        )

    def handover(self, command):
        row = self.get(command)
        terms, p = row["terms"], command.payload
        right = self.owner.rights[row["grant_id"]]
        now = self.ctx.clock.seconds()
        if (
            row["status"] not in {"awaiting_handover", "occupied"}
            or right["revoked"]
            or not right["start_sec"] <= now < right["end_sec"]
        ):
            raise CommandRejected(
                "terms_state",
                "handover requires an unreturned right inside its interval",
            )
        if row["status"] == "occupied":
            return CommandPlan(dict(lease_id=p["lease_id"], status="occupied"))
        if self.deposit(row)["held_cents"] < terms["deposit_cents"]:
            raise CommandRejected(
                "terms_state",
                "the agreed deposit must actually be held before handover",
            )
        confirmation = dict(
            party_ref=command.actor_ref, condition=p["condition"], at_sec=now
        )
        confirmations = {**row["handover"], command.actor_ref: confirmation}
        events = [
            self.event("LeaseHandoverConfirmed", lease_id=p["lease_id"], **confirmation)
        ]
        ready = self.confirmed(confirmations, terms)
        if ready:
            events.append(
                self.event(
                    "AssetRightHandedOver",
                    **self.owner._right_identity(right),
                    at_sec=now,
                )
            )
        return CommandPlan(
            dict(
                lease_id=p["lease_id"],
                status="occupied" if ready else "awaiting_handover",
            ),
            tuple(events),
            changed_refs=("lease:" + p["lease_id"], "asset-right:" + row["grant_id"]),
        )

    def return_home(self, command):
        row = self.get(command)
        terms, p = row["terms"], command.payload
        if row["status"] == "returned":
            return CommandPlan(dict(lease_id=p["lease_id"], status="returned"))
        if row["status"] not in {"occupied", "return_pending"}:
            raise CommandRejected(
                "terms_state", "only handed-over premises can be returned"
            )
        now = self.ctx.clock.seconds()
        confirmation = dict(
            party_ref=command.actor_ref, condition=p["condition"], at_sec=now
        )
        confirmations = {**row["returns"], command.actor_ref: confirmation}
        events = [
            self.event("LeaseReturnConfirmed", lease_id=p["lease_id"], **confirmation)
        ]
        changed = ["lease:" + p["lease_id"]]
        right = self.owner.rights[row["grant_id"]]
        # The tenant can relinquish access before the landlord accepts condition.
        if command.actor_ref == terms["tenant_ref"] and not right["revoked"]:
            events.append(
                self.event(
                    "AssetRightRevoked",
                    **self.owner._right_identity(right),
                    reason="tenant returned possession",
                    at_sec=now,
                )
            )
            changed.extend(
                ("asset-right:" + row["grant_id"], "asset:" + terms["asset_id"])
            )
        ready = self.confirmed(confirmations, terms)
        if ready:
            stop = self.ctx.get_system("payments").billing_book.plan_end_performance(
                row["rent_schedule_id"]
            )
            events.extend(stop.events)
            changed.extend(stop.changed_refs)
        return CommandPlan(
            dict(
                lease_id=p["lease_id"], status="returned" if ready else "return_pending"
            ),
            tuple(events),
            changed_refs=tuple(changed),
        )

    def pay_deposit(self, command):
        row = self.get(command)
        terms, p = row["terms"], command.payload
        require_party(command, terms["tenant_ref"])
        if (
            row["deposit_ref"]
            or terms["deposit_cents"] == 0
            or row["status"] != "awaiting_handover"
        ):
            raise CommandRejected(
                "terms_state", "one unpaid agreed deposit before handover required"
            )
        if self.ctx.clock.seconds() >= terms["ends_at_sec"]:
            raise CommandRejected("terms_state", "lease interval has ended")
        billing = self.ctx.get_system("payments").billing_book
        amount = terms["deposit_cents"] / 100
        plan = billing.transfer(
            replace(
                command,
                kind="payment.transfer",
                payload=dict(
                    ref=p["transfer_ref"],
                    payer_ref=terms["tenant_ref"],
                    payee_ref=terms["landlord_ref"],
                    amount=amount,
                    currency=terms["currency"],
                ),
            )
        )
        return CommandPlan(
            dict(lease_id=p["lease_id"], status="posted"),
            (
                *plan.events,
                self.event(
                    "LeaseDepositLinked",
                    lease_id=p["lease_id"],
                    transfer_ref=p["transfer_ref"],
                ),
            ),
            changed_refs=(*plan.changed_refs, "lease:" + p["lease_id"]),
        )

    def refund_deposit(self, command):
        row = self.get(command)
        p, terms = command.payload, row["terms"]
        require_party(command, terms["landlord_ref"])
        if not row["deposit_ref"]:
            raise CommandRejected(
                "terms_state", "an actual deposit payment is required"
            )
        billing = self.ctx.get_system("payments").billing_book
        plan = billing.refund(
            replace(
                command,
                kind="payment.transfer.refund",
                payload=dict(
                    original_ref=row["deposit_ref"],
                    ref=p["transfer_ref"],
                    amount=p["amount_cents"] / 100,
                ),
            )
        )
        return CommandPlan(
            dict(lease_id=p["lease_id"], status="refunded"),
            plan.events,
            changed_refs=(*plan.changed_refs, "lease:" + p["lease_id"]),
        )

    def read(self, payload, actor_ref, resource_ref, constraints):
        row = self.leases.get(payload["lease_id"])
        if not row or actor_ref not in (
            row["terms"]["tenant_ref"],
            row["terms"]["landlord_ref"],
        ):
            return {"lease": None}
        return {
            "lease": {
                **deepcopy(row),
                "deposit": self.deposit(row),
                "right": deepcopy(self.owner.rights[row["grant_id"]]),
                "tenant_has_access": self.owner.access(
                    row["terms"]["asset_id"], row["terms"]["tenant_ref"], "access"
                ),
            }
        }

    def reduce(self, event):
        p = event.payload
        if event.type == "LeaseStarted":
            row = deepcopy(p["lease"])
            self._by_grant[row["grant_id"]] = row["lease_id"]
        else:
            row = deepcopy(self.leases[p["lease_id"]])
            if event.type == "LeaseDepositLinked":
                row["deposit_ref"] = p["transfer_ref"]
            else:
                key = (
                    "handover" if event.type == "LeaseHandoverConfirmed" else "returns"
                )
                row[key][p["party_ref"]] = deepcopy(p)
                row["history"].append(dict(kind=event.type, **deepcopy(p)))
                ready = self.confirmed(row[key], row["terms"])
                row["status"] = (
                    ("occupied" if ready else "awaiting_handover")
                    if key == "handover"
                    else ("returned" if ready else "return_pending")
                )
        self.leases[row["lease_id"]] = row

    def check(self):
        for row in self.leases.values():
            right = self.owner.rights[row["grant_id"]]
            terms = row["terms"]
            if (
                right["asset_id"],
                right["owner_ref"],
                right["grantee_ref"],
                right["contract_ref"],
            ) != (
                terms["asset_id"],
                terms["landlord_ref"],
                terms["tenant_ref"],
                row["contract_id"],
            ):
                raise ValueError("lease differs from authoritative asset right")
            if row["status"] == "occupied" and right["handed_over_at_sec"] is None:
                raise ValueError("occupied lease lacks actual handover")
            if row["status"] == "returned" and not right["revoked"]:
                raise ValueError("returned lease retains access")
            if row["deposit_ref"]:
                transfer = self.ctx.get_system("payments").billing_book.transfers[
                    row["deposit_ref"]
                ]
                if (
                    transfer["payer_ref"],
                    transfer["payee_ref"],
                    round(transfer["amount"] * 100),
                    transfer["reversal_of"],
                ) != (
                    terms["tenant_ref"],
                    terms["landlord_ref"],
                    terms["deposit_cents"],
                    "",
                ):
                    raise ValueError("deposit must be its own actual payment")

    def manages(self, grant_id):
        return grant_id in self._by_grant

    def snapshot(self):
        return deepcopy(self.leases)

    def restore(self, state):
        self.leases = deepcopy(state)
        self._by_grant = {row["grant_id"]: key for key, row in self.leases.items()}
