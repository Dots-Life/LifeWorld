"""Billing evidence from authorized cumulative readings, not a resource simulator.

No readings are fabricated on a query or a timer. Providers or packages submit
explicit observed readings; the service contract fixes the unit and tariff.
"""

from copy import deepcopy
from ..kernel import CommandPlan, CommandRejected
from .signed_terms import signed_terms, validate_command, require_party


class MeteredBillingBook:
    name = "payments"

    def __init__(self, owner):
        self.owner, self.ctx = owner, owner.ctx
        self.meters = {}

    def register(self):
        registry = self.ctx.kernel.registry
        for suffix, method in (
            ("open", self.open),
            ("reading.record", self.record),
            ("bill", self.bill),
        ):
            registry.register_command("payment.meter." + suffix, method)
        registry.register_query("payment.meter.read", self.read)
        for name in (
            "MeterAccountOpened",
            "MeterReadingRecorded",
            "MeterConsumptionBilled",
        ):
            self.ctx.bus.subscribe(
                name, self.reduce, subscriber_name="payments", priority=0
            )
        registry.register_invariant("metered_billing", self.check)

    def event(self, name, **payload):
        return self.owner.billing_book.event(name, **payload)

    def open(self, command):
        validate_command(command)
        p = command.payload
        terms = signed_terms(self.ctx, p["contract_id"], "metered_service")
        require_party(command, terms["provider_ref"])
        if p["meter_id"] in self.meters or any(
            row["contract_id"] == p["contract_id"]
            or row["terms"]["meter_ref"] == terms["meter_ref"]
            and row["terms"]["starts_at_sec"] < terms["ends_at_sec"]
            and terms["starts_at_sec"] < row["terms"]["ends_at_sec"]
            for row in self.meters.values()
        ):
            raise CommandRejected(
                "terms_conflict", "this meter interval or contract is already assigned"
            )
        if self.ctx.clock.seconds() >= terms["ends_at_sec"]:
            raise CommandRejected("terms_state", "the service interval has ended")
        billing = self.owner.billing_book
        for party in (terms["customer_ref"], terms["provider_ref"]):
            if billing.account(party)[0]["currency"] != terms["currency"]:
                raise CommandRejected(
                    "invalid_terms", "metering requires matching funded accounts"
                )
        row = dict(
            **p,
            terms=terms,
            readings={},
            last_reading_id="",
            billed_reading_id="",
            charge_numerator=0,
            billed_cents=0,
            bills=[],
        )
        return CommandPlan(
            dict(meter_id=p["meter_id"], status="open"),
            (self.event("MeterAccountOpened", meter=row),),
            changed_refs=("meter:" + p["meter_id"],),
        )

    def get(self, command):
        validate_command(command)
        row = self.meters.get(command.payload["meter_id"])
        if not row:
            raise CommandRejected("terms_not_found", "known meter account required")
        require_party(command, row["terms"]["provider_ref"])
        return row

    def record(self, command):
        row = self.get(command)
        p, t = command.payload, row["terms"]
        now = self.ctx.clock.seconds()
        previous = row["readings"].get(row["last_reading_id"])
        if (
            p["reading_id"] in row["readings"]
            or not t["starts_at_sec"]
            <= p["observed_at_sec"]
            <= min(now, t["ends_at_sec"])
            or previous
            and (
                p["observed_at_sec"] <= previous["observed_at_sec"]
                or p["quantity"] < previous["quantity"]
            )
        ):
            raise CommandRejected(
                "invalid_reading",
                "unused, ordered, nondecreasing readings inside the service interval required",
            )
        reading = {
            **deepcopy(p),
            "issuer_ref": command.actor_ref,
            "recorded_at_sec": now,
            "meter_ref": t["meter_ref"],
            "unit": t["unit"],
            "quantity_scale": t["quantity_scale"],
        }
        return CommandPlan(
            dict(meter_id=p["meter_id"], reading_id=p["reading_id"]),
            (
                self.event(
                    "MeterReadingRecorded", meter_id=p["meter_id"], reading=reading
                ),
            ),
            changed_refs=("meter:" + p["meter_id"],),
        )

    def bill(self, command):
        row = self.get(command)
        p, terms = command.payload, row["terms"]
        if (
            not row["billed_reading_id"]
            or p["reading_id"] != row["last_reading_id"]
            or p["reading_id"] == row["billed_reading_id"]
        ):
            raise CommandRejected(
                "invalid_reading", "a new latest reading after a baseline is required"
            )
        first, last = (
            row["readings"][row["billed_reading_id"]],
            row["readings"][p["reading_id"]],
        )
        quantity = last["quantity"] - first["quantity"]
        numerator = row["charge_numerator"] + quantity * terms["unit_price_cents"]
        # Round the cumulative charge, carrying fractional cents across statements.
        total_cents = (2 * numerator + terms["quantity_scale"]) // (
            2 * terms["quantity_scale"]
        )
        cents = total_cents - row["billed_cents"]
        plan = self.owner.billing_book.plan_receivable(
            bill_id=p["bill_id"],
            source_ref="meter:" + row["meter_id"],
            debtor=terms["customer_ref"],
            creditor=terms["provider_ref"],
            amount_cents=cents,
            due_sec=self.ctx.clock.seconds() + terms["payment_window_sec"],
            basis=dict(
                contract_id=row["contract_id"],
                meter_id=row["meter_id"],
                from_reading=first["reading_id"],
                to_reading=last["reading_id"],
                quantity=quantity,
                unit=terms["unit"],
                quantity_scale=terms["quantity_scale"],
                unit_price_cents=terms["unit_price_cents"],
                rounding="cumulative_half_up",
            ),
        )
        return CommandPlan(
            dict(bill_id=p["bill_id"], amount_cents=cents),
            (
                *plan.events,
                self.event(
                    "MeterConsumptionBilled",
                    **p,
                    quantity=quantity,
                    amount_cents=cents,
                    charge_numerator=numerator,
                ),
            ),
            plan.schedules,
            changed_refs=(*plan.changed_refs, "meter:" + row["meter_id"]),
        )

    def read(self, payload, actor_ref, resource_ref, constraints):
        row = self.meters.get(payload["meter_id"])
        return {
            "meter": deepcopy(row)
            if row
            and actor_ref
            in (row["terms"]["provider_ref"], row["terms"]["customer_ref"])
            else None
        }

    def reduce(self, event):
        p = event.payload
        if event.type == "MeterAccountOpened":
            self.meters[p["meter"]["meter_id"]] = deepcopy(p["meter"])
            return
        row = deepcopy(self.meters[p["meter_id"]])
        if event.type == "MeterReadingRecorded":
            reading = p["reading"]
            row["readings"][reading["reading_id"]] = deepcopy(reading)
            row["last_reading_id"] = reading["reading_id"]
            if not row["billed_reading_id"]:
                row["billed_reading_id"] = reading["reading_id"]
        else:
            row["billed_reading_id"] = p["reading_id"]
            row["billed_cents"] += p["amount_cents"]
            row["charge_numerator"] = p["charge_numerator"]
            row["bills"].append(p["bill_id"])
        self.meters[p["meter_id"]] = row

    def check(self):
        for key, row in self.meters.items():
            if key != row["meter_id"] or row["billed_cents"] < 0:
                raise ValueError("invalid metered account")
            total = sum(
                round(self.owner.billing_book.bills[ref]["amount"] * 100)
                for ref in row["bills"]
            )
            if total != row["billed_cents"]:
                raise ValueError("metered statements differ from actual bills")



    def snapshot(self):
        return deepcopy(self.meters)

    def restore(self, state):
        self.meters = deepcopy(state)
