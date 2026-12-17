"""Payments-owned recurring receivables and conserved, explicitly funded transfers.

A billing schedule is an accepted fixed financial term, not a second contract
or an inferred legal penalty. Only actual billing/expiry boundaries are queued.
"""

from copy import deepcopy

from ..core.billing_contracts import BILLING_EVENTS
from ..core.events import Event
from ..kernel import CommandEnvelope, CommandPlan, CommandRejected, ScheduleRequest


class BillingBook:
    name = "payments"

    def __init__(self, owner):
        self.owner, self.ctx = owner, owner.ctx
        self.schedules, self.bills, self.transfers = {}, {}, {}

    def register(self):
        registry = self.ctx.kernel.registry
        for suffix, planner in (
            ("schedule.propose", self.propose),
            ("schedule.accept", self.accept),
            ("schedule.stop", self.stop),
            ("autopay.set", self.autopay),
            ("bill.pay", self.pay),
            ("transfer", self.transfer),
            ("transfer.refund", self.refund),
            ("bill.issue", self.issue),
            ("bill.overdue", self.overdue),
        ):
            registry.register_command("payment." + suffix, planner)
        for suffix, reader in (
            ("schedule.read", self.read_schedule),
            ("bill.read", self.read_bill),
            ("transfer.read", self.read_transfer),
            ("bills.list", self.list_bills),
        ):
            registry.register_query("payment." + suffix, reader)
        for kind in BILLING_EVENTS:
            self.ctx.bus.subscribe(
                kind, self.reduce, subscriber_name=self.name, priority=0
            )
        registry.register_invariant("billing_and_transfers", self.check)

    def validate(self, command):
        from ..authoring.contracts import capability

        try:
            capability(command.kind, kind="command").validate_input(command.payload)
        except ValueError as exc:
            raise CommandRejected("invalid_billing", str(exc)) from exc

    def account(self, ref):
        resident = self.owner.accounts.get(ref)
        fund = self.owner.funding_accounts.get(ref)
        if bool(resident) == bool(fund):
            raise CommandRejected(
                "account_not_found", "one unambiguous funded account required"
            )
        return (resident, "bank_balance") if resident else (fund, "balance")

    def authorized(self, command, principal):
        if command.actor_ref == principal:
            return True
        return self.ctx.has_system("authority") and self.ctx.get_system(
            "authority"
        ).allows(
            command.actor_ref,
            command.kind,
            "account:" + principal,
            principal_ref=principal,
        )

    def require_principal(self, command, principal):
        if not self.authorized(command, principal):
            raise CommandRejected(
                "billing_forbidden",
                "the actual account principal must authorize this action",
            )

    def limit(self, command, amount):
        limit = command.authorization.get("max_amount")
        if limit is None or amount > self.owner._money(limit):
            raise CommandRejected(
                "payment_limit_exceeded", "explicit sufficient payment limit required"
            )

    def event(self, kind, **payload):
        return Event(kind, deepcopy(payload), source="system:payments")

    def schedule(self, kind, payload, at, key):
        return ScheduleRequest(
            at,
            CommandEnvelope(kind, payload, source="system:payments"),
            "payments",
            8,
            key,
        )

    def _get(self, collection, key):
        value = collection.get(key)
        if value is None:
            raise CommandRejected(
                "billing_not_found", "known financial record required"
            )
        return value

    def propose(self, command):
        self.validate(command)
        p = command.payload
        key = p["schedule_id"]
        if key in self.schedules:
            raise CommandRejected(
                "billing_exists", "billing term identity is already used"
            )
        if p["debtor_ref"] == p["creditor_ref"]:
            raise CommandRejected(
                "invalid_billing", "distinct financial parties required"
            )
        accepted = [
            party
            for party in (p["debtor_ref"], p["creditor_ref"])
            if self.authorized(command, party)
        ]
        if not accepted:
            raise CommandRejected(
                "billing_forbidden", "a financial party must propose the term"
            )
        return self._schedule_plan(p, accepted)

    def _schedule_plan(self, p, accepted):
        key = p["schedule_id"]
        if key in self.schedules:
            raise CommandRejected("billing_exists", "billing term identity is already used")
        amount = self.owner._money(p["amount"], positive=True)
        for principal in (p["debtor_ref"], p["creditor_ref"]):
            if self.account(principal)[0]["currency"] != p["currency"]:
                raise CommandRejected(
                    "currency_mismatch",
                    "billing parties require the same supported currency",
                )
        temporal = self.ctx.get_system("temporal")
        dates = []
        for index in range(p["recurrence"]["periods"]):
            due = temporal.recurrence_at(p["recurrence"], index)
            if due is not None:
                sec = self.ctx.clock.sec_of(due)
                if sec < self.ctx.clock.seconds():
                    raise CommandRejected(
                        "invalid_billing", "new billing terms cannot backdate debt"
                    )
                dates.append(dict(index=index, due_sec=sec))
        if not dates or any(
            a["due_sec"] > b["due_sec"] for a, b in zip(dates, dates[1:])
        ):
            raise CommandRejected(
                "invalid_billing", "at least one ordered future occurrence required"
            )
        row = {
            **deepcopy(p),
            "amount": amount,
            "occurrences": dates,
            "accepted": accepted,
            "status": "proposed",
            "autopay": None,
            "history": [],
        }
        # Even an agent delegated by both sides explicitly accepts the term next.
        return CommandPlan(
            dict(schedule_id=key, status="proposed"),
            (self.event("PaymentScheduleProposed", schedule=row),),
            changed_refs=("payment-schedule:" + key,),
        )

    def plan_signed_schedule(self, command, contract_id, kind, payload):
        """Compose an agreed schedule without treating signatures as autopay."""
        from .signed_terms import signed_terms, require_party
        terms = signed_terms(self.ctx, contract_id, kind)
        parties = (payload["debtor_ref"], payload["creditor_ref"])
        require_party(command, *parties)
        plan = self._schedule_plan(payload, list(parties))
        row = plan.events[0].payload["schedule"]
        if any(not terms["starts_at_sec"] <= x["due_sec"] <= terms["ends_at_sec"] for x in row["occurrences"]):
            raise CommandRejected("invalid_terms", "billing boundaries must be inside the agreed term")
        return CommandPlan(
            plan.result,
            (*plan.events, self.event("PaymentScheduleAccepted", schedule_id=row["schedule_id"],
                                     actor_ref=parties[0], at_sec=self.ctx.clock.seconds())),
            (self._next_issue(row, 0),), changed_refs=plan.changed_refs,
        )

    def plan_end_performance(self, schedule_id):
        """Owner coordination after actual performance ends; existing bills survive."""
        row = self._get(self.schedules, schedule_id)
        return CommandPlan(events=() if row["status"] == "stopped" else (
            self.event("PaymentScheduleStopped", schedule_id=schedule_id, at_sec=self.ctx.clock.seconds()),
        ), changed_refs=("payment-schedule:" + schedule_id,))

    def plan_receivable(self, *, bill_id, source_ref, debtor, creditor, amount_cents, due_sec, basis):
        """Money-owner entry point for a measured, already-authorized obligation."""
        if bill_id in self.bills:
            raise CommandRejected("billing_exists", "bill identity is already used")
        bill = dict(bill_id=bill_id, schedule_id=source_ref, index=0,
                    debtor_ref=debtor, creditor_ref=creditor,
                    amount=amount_cents / 100, remaining=amount_cents / 100,
                    currency="CNY", due_sec=due_sec, overdue_sec=due_sec,
                    status="due" if amount_cents else "paid", transfers=[], history=[], basis=deepcopy(basis))
        return CommandPlan(
            events=(self.event("PaymentBillIssued", bill=bill, **{k: bill[k] for k in
                    ("bill_id", "debtor_ref", "creditor_ref", "amount", "currency", "due_sec")}),),
            schedules=(self.schedule("payment.bill.overdue", dict(bill_id=bill_id), due_sec, "overdue:" + bill_id),)
                      if amount_cents else (), changed_refs=("bill:" + bill_id,),
        )

    def accept(self, command):
        self.validate(command)
        row = self._get(self.schedules, command.payload["schedule_id"])
        if row["status"] != "proposed":
            raise CommandRejected(
                "billing_state", "only a proposed term can be accepted"
            )
        parties = [
            p
            for p in (row["debtor_ref"], row["creditor_ref"])
            if self.authorized(command, p)
        ]
        if not parties:
            raise CommandRejected(
                "billing_forbidden", "financial party consent required"
            )
        if row["occurrences"][0]["due_sec"] < self.ctx.clock.seconds():
            raise CommandRejected(
                "billing_state", "expired proposal must be reissued with future terms"
            )
        events = tuple(
            self.event(
                "PaymentScheduleAccepted",
                schedule_id=row["schedule_id"],
                actor_ref=p,
                at_sec=self.ctx.clock.seconds(),
            )
            for p in parties
            if p not in row["accepted"]
        )
        active = set(row["accepted"]) | set(parties) == {
            row["debtor_ref"],
            row["creditor_ref"],
        }
        # Already recorded consent can still activate a jointly represented proposal.
        if active and not events:
            events = (
                self.event(
                    "PaymentScheduleAccepted",
                    schedule_id=row["schedule_id"],
                    actor_ref=parties[0],
                    at_sec=self.ctx.clock.seconds(),
                ),
            )
        schedules = (self._next_issue(row, 0),) if active else ()
        return CommandPlan(
            dict(
                schedule_id=row["schedule_id"],
                status="active" if active else "proposed",
            ),
            events,
            schedules,
            changed_refs=("payment-schedule:" + row["schedule_id"],),
        )

    def _next_issue(self, row, position):
        occurrence = row["occurrences"][position]
        key = row["schedule_id"]
        return self.schedule(
            "payment.bill.issue",
            dict(schedule_id=key, position=position),
            occurrence["due_sec"],
            f"billing:{key}:{occurrence['index']}",
        )

    def stop(self, command):
        self.validate(command)
        row = self._get(self.schedules, command.payload["schedule_id"])
        self.require_principal(command, row["creditor_ref"])
        return CommandPlan(
            dict(schedule_id=row["schedule_id"], status="stopped"),
            ()
            if row["status"] == "stopped"
            else (
                self.event(
                    "PaymentScheduleStopped",
                    schedule_id=row["schedule_id"],
                    at_sec=self.ctx.clock.seconds(),
                ),
            ),
            changed_refs=("payment-schedule:" + row["schedule_id"],),
        )

    def autopay(self, command):
        self.validate(command)
        p = command.payload
        row = self._get(self.schedules, p["schedule_id"])
        self.require_principal(command, row["debtor_ref"])
        limit = self.owner._money(p["max_amount"])
        if (
            row["status"] != "active"
            or p["enabled"]
            and p["expires_at_sec"] <= self.ctx.clock.seconds()
        ):
            raise CommandRejected(
                "billing_state", "active term and future payment authorization required"
            )
        if p["enabled"]:
            self.limit(command, limit)
        return CommandPlan(
            dict(schedule_id=p["schedule_id"], enabled=p["enabled"]),
            (self.event("PaymentAutopayChanged", **{**p, "max_amount": limit}),),
            changed_refs=("payment-schedule:" + p["schedule_id"],),
        )

    def issue(self, command):
        row = self._get(self.schedules, command.payload["schedule_id"])
        position = command.payload["position"]
        item = row["occurrences"][position]
        key = f"{row['schedule_id']}:{item['index']}"
        if (
            row["status"] != "active"
            or key in self.bills
            or self.ctx.clock.seconds() < item["due_sec"]
        ):
            return CommandPlan()
        bill = dict(
            bill_id=key,
            schedule_id=row["schedule_id"],
            index=item["index"],
            debtor_ref=row["debtor_ref"],
            creditor_ref=row["creditor_ref"],
            amount=row["amount"],
            remaining=row["amount"],
            currency=row["currency"],
            due_sec=item["due_sec"],
            overdue_sec=item["due_sec"] + row["grace_sec"],
            status="due",
            transfers=[],
            history=[],
        )
        events = [self.event("PaymentBillIssued", bill=bill, **{key: bill[key] for key in ("bill_id", "debtor_ref", "creditor_ref", "amount", "currency", "due_sec")})]
        schedules = [
            self.schedule(
                "payment.bill.overdue",
                dict(bill_id=key),
                bill["overdue_sec"],
                "overdue:" + key,
            )
        ]
        if position + 1 < len(row["occurrences"]):
            schedules.append(self._next_issue(row, position + 1))
        auto = row["autopay"]
        if (
            auto
            and auto["enabled"]
            and auto["expires_at_sec"] > self.ctx.clock.seconds()
        ):
            try:
                if auto["max_amount"] < bill["amount"]:
                    raise CommandRejected(
                        "payment_limit_exceeded", "bill exceeds agreed autopay limit"
                    )
                events.extend(
                    self._bill_payment(bill, "autopay:" + key, bill["amount"])
                )
            except CommandRejected as exc:
                if exc.code not in {"insufficient_funds", "payment_limit_exceeded"}:
                    raise
                events.append(
                    self.event(
                        "PaymentBillAttemptFailed",
                        bill_id=key,
                        reason=exc.code,
                        at_sec=self.ctx.clock.seconds(),
                    )
                )
        return CommandPlan(
            events=tuple(events),
            schedules=tuple(schedules),
            changed_refs=("bill:" + key,),
        )

    def overdue(self, command):
        row = self._get(self.bills, command.payload["bill_id"])
        if (
            row["remaining"] == 0
            or row["status"] == "overdue"
            or self.ctx.clock.seconds() < row["overdue_sec"]
        ):
            return CommandPlan()
        return CommandPlan(
            events=(
                self.event(
                    "PaymentBillOverdue",
                    **{k: row[k] for k in ("bill_id", "debtor_ref", "creditor_ref")},
                    at_sec=self.ctx.clock.seconds(),
                ),
            ),
            changed_refs=("bill:" + row["bill_id"],),
        )

    def _transfer_event(self, ref, payer, payee, amount, currency, reversal_of=""):
        self.owner._unused_payment_reference(ref)
        if ref in self.transfers or payer == payee:
            raise CommandRejected(
                "payment_already_posted",
                "unused transfer reference and distinct parties required",
            )
        amount = self.owner._money(amount, positive=True)
        src, field = self.account(payer)
        dst, _ = self.account(payee)
        if (
            src["currency"] != currency
            or dst["currency"] != currency
            or currency != "CNY"
        ):
            raise CommandRejected(
                "currency_mismatch",
                "same supported currency required; conversion is not inferred",
            )
        if src[field] < amount:
            raise CommandRejected(
                "insufficient_funds", "transfer requires actual cleared funds"
            )
        return self.event(
            "PaymentTransferPosted",
            ref=ref,
            payer_ref=payer,
            payee_ref=payee,
            amount=amount,
            currency=currency,
            reversal_of=reversal_of,
            at_sec=self.ctx.clock.seconds(),
        )

    def transfer(self, command):
        self.validate(command)
        p = command.payload
        self.require_principal(command, p["payer_ref"])
        self.limit(command, p["amount"])
        event = self._transfer_event(
            p["ref"], p["payer_ref"], p["payee_ref"], p["amount"], p["currency"]
        )
        return CommandPlan(
            dict(ref=p["ref"], status="posted"),
            (event,),
            changed_refs=(
                "account:" + p["payer_ref"],
                "account:" + p["payee_ref"],
                "transfer:" + p["ref"],
            ),
        )

    def instruction_refunded(self, ref):
        return round(
            sum(
                row["amount"]
                for row in self.transfers.values()
                if row["reversal_of"] == ref
            ),
            2,
        )

    def _refund_original(self, ref):
        if ref in self.transfers:
            return self.transfers[ref]
        instruction = self.owner.instruction_book.instructions.get(ref)
        if not instruction or instruction["status"] != "posted":
            raise CommandRejected(
                "billing_not_found", "an actual posted original payment is required"
            )
        payer, payee = instruction["user"], instruction["provider_ref"]
        if instruction["direction"] == "provider_to_resident":
            payer, payee = payee, payer
        return dict(
            ref=ref,
            payer_ref=payer,
            payee_ref=payee,
            amount=instruction["amount"],
            currency=instruction["currency"],
            reversal_of="",
            refunded=self.instruction_refunded(ref),
        )

    def refund(self, command):
        self.validate(command)
        p = command.payload
        if self.owner.debt_book.transfer_bound(p["original_ref"]):
            raise CommandRejected("financial_transfer_bound", "loan postings require a debt-specific adjustment; a cash refund cannot rewrite principal history")
        original = self._refund_original(p["original_ref"])
        self.require_principal(command, original["payee_ref"])
        self.limit(command, p["amount"])
        amount = self.owner._money(p["amount"], positive=True)
        if original["reversal_of"] or amount > round(
            original["amount"] - original["refunded"], 2
        ):
            raise CommandRejected(
                "refund_exceeds_payment",
                "refund must stay within the original transfer",
            )
        event = self._transfer_event(
            p["ref"],
            original["payee_ref"],
            original["payer_ref"],
            amount,
            original["currency"],
            original["ref"],
        )
        events = [event]
        changed = ["transfer:" + p["original_ref"], "transfer:" + p["ref"]]
        for bill in self.bills.values():
            if original["ref"] in bill["transfers"]:
                events.append(
                    self.event(
                        "PaymentBillPaymentReversed",
                        bill_id=bill["bill_id"],
                        transfer_ref=p["ref"],
                        amount=amount,
                        debtor_ref=bill["debtor_ref"],
                        creditor_ref=bill["creditor_ref"],
                        at_sec=self.ctx.clock.seconds(),
                    )
                )
                changed.append("bill:" + bill["bill_id"])
        return CommandPlan(
            dict(ref=p["ref"], status="posted"),
            tuple(events),
            changed_refs=tuple(changed),
        )

    def _bill_payment(self, bill, ref, amount):
        if amount > bill["remaining"]:
            raise CommandRejected("invalid_amount", "payment exceeds remaining bill")
        event = self._transfer_event(
            ref, bill["debtor_ref"], bill["creditor_ref"], amount, bill["currency"]
        )
        return [
            event,
            self.event(
                "PaymentBillPaid",
                bill_id=bill["bill_id"],
                transfer_ref=ref,
                amount=event.payload["amount"],
                debtor_ref=bill["debtor_ref"],
                creditor_ref=bill["creditor_ref"],
                at_sec=self.ctx.clock.seconds(),
            ),
        ]

    def pay(self, command):
        self.validate(command)
        p = command.payload
        bill = self._get(self.bills, p["bill_id"])
        self.require_principal(command, bill["debtor_ref"])
        self.limit(command, p["amount"])
        amount = self.owner._money(p["amount"], positive=True)
        events = self._bill_payment(bill, p["transfer_ref"], amount)
        return CommandPlan(
            dict(
                bill_id=bill["bill_id"], remaining=round(bill["remaining"] - amount, 2)
            ),
            tuple(events),
            changed_refs=("bill:" + bill["bill_id"], "transfer:" + p["transfer_ref"]),
        )

    def read_schedule(self, payload, actor_ref, resource_ref, constraints):
        return self._read("schedule", self.schedules, payload["schedule_id"], actor_ref)

    def read_bill(self, payload, actor_ref, resource_ref, constraints):
        return self._read("bill", self.bills, payload["bill_id"], actor_ref)

    def read_transfer(self, payload, actor_ref, resource_ref, constraints):
        return self._read("transfer", self.transfers, payload["ref"], actor_ref)

    def list_bills(self, payload, actor_ref, resource_ref, constraints):
        return {
            "bills": [
                deepcopy(row)
                for row in self.bills.values()
                if actor_ref in (row["debtor_ref"], row["creditor_ref"])
            ]
        }

    def _read(self, output, collection, key, actor_ref):
        row = collection.get(key)
        parties = (
            ("payer_ref", "payee_ref")
            if output == "transfer"
            else ("debtor_ref", "creditor_ref")
        )
        return {
            output: deepcopy(row)
            if row and actor_ref in tuple(row[k] for k in parties)
            else None
        }

    def reduce(self, event):
        p, kind = event.payload, event.type
        if kind == "PaymentScheduleProposed":
            row = deepcopy(p["schedule"])
            if row["schedule_id"] in self.schedules:
                raise ValueError("duplicate billing term")
            self.schedules[row["schedule_id"]] = row
        elif kind.startswith("PaymentSchedule") or kind == "PaymentAutopayChanged":
            row = deepcopy(self.schedules[p["schedule_id"]])
            self.schedules[p["schedule_id"]] = row
            if kind == "PaymentScheduleAccepted":
                if row["status"] != "proposed" or p["actor_ref"] not in (
                    row["debtor_ref"],
                    row["creditor_ref"],
                ):
                    raise ValueError("invalid financial consent")
                if p["actor_ref"] not in row["accepted"]:
                    row["accepted"].append(p["actor_ref"])
                if set(row["accepted"]) == {row["debtor_ref"], row["creditor_ref"]}:
                    row["status"] = "active"
            elif kind == "PaymentScheduleStopped":
                row["status"] = "stopped"
            else:
                row["autopay"] = deepcopy(p)
            row["history"].append(dict(kind=kind, **deepcopy(p)))
        elif kind == "PaymentBillIssued":
            bill = deepcopy(p["bill"])
            if bill["bill_id"] in self.bills:
                raise ValueError("duplicate bill")
            self.bills[bill["bill_id"]] = bill
        elif kind == "PaymentTransferPosted":
            if p["ref"] in self.transfers:
                raise ValueError("duplicate transfer")
            src, sf = self.account(p["payer_ref"])
            dst, df = self.account(p["payee_ref"])
            if src[sf] < p["amount"]:
                raise ValueError("posted transfer is not funded")
            src[sf] = round(src[sf] - p["amount"], 2)
            dst[df] = round(dst[df] + p["amount"], 2)
            self.transfers[p["ref"]] = {**deepcopy(p), "refunded": 0.0}
            if p["reversal_of"] in self.transfers:
                original = self.transfers[p["reversal_of"]]
                self.transfers[p["reversal_of"]] = {
                    **original,
                    "refunded": round(original["refunded"] + p["amount"], 2),
                }
            # Ledger entries are projections of this same two-sided transfer.
            for principal, signed, method in (
                (p["payer_ref"], -p["amount"], "transfer_debit"),
                (p["payee_ref"], p["amount"], "transfer_credit"),
            ):
                if principal in self.owner.accounts:
                    self.owner.append_posting(
                        dict(
                            user=principal,
                            amount=signed,
                            currency=p["currency"],
                            merchant=p["payee_ref"] if signed < 0 else p["payer_ref"],
                            method=method,
                            ref=p["ref"],
                            at=self.ctx.clock.iso(),
                            at_sec=self.ctx.clock.seconds(),
                            event_store_position=self.ctx.kernel.event_store.position,
                            bank_amount=abs(signed),
                            credit_amount=0.0,
                            balance_after=self.owner.accounts[principal][
                                "bank_balance"
                            ],
                        )
                    )
        else:
            bill = deepcopy(self.bills[p["bill_id"]])
            self.bills[p["bill_id"]] = bill
            if kind == "PaymentBillPaid":
                transfer = self.transfers[p["transfer_ref"]]
                if (
                    transfer["payer_ref"],
                    transfer["payee_ref"],
                    transfer["amount"],
                ) != (bill["debtor_ref"], bill["creditor_ref"], p["amount"]) or p[
                    "transfer_ref"
                ] in bill["transfers"]:
                    raise ValueError(
                        "bill payment does not match an unused actual transfer"
                    )
                bill["remaining"] = round(bill["remaining"] - p["amount"], 2)
                bill["transfers"].append(p["transfer_ref"])
                if bill["remaining"] == 0:
                    bill["status"] = "paid"
            elif kind == "PaymentBillPaymentReversed":
                transfer = self.transfers[p["transfer_ref"]]
                if (
                    transfer["reversal_of"] not in bill["transfers"]
                    or transfer["amount"] != p["amount"]
                ):
                    raise ValueError("bill reversal requires the original payment")
                bill["remaining"] = round(bill["remaining"] + p["amount"], 2)
                bill["status"] = (
                    "overdue" if p["at_sec"] >= bill["overdue_sec"] else "due"
                )
            elif kind == "PaymentBillOverdue":
                bill["status"] = "overdue"
            bill["history"].append(dict(kind=kind, **deepcopy(p)))



    def snapshot(self):
        return deepcopy(
            dict(schedules=self.schedules, bills=self.bills, transfers=self.transfers)
        )

    def restore(self, state):
        if type(state) is not dict or set(state) != {"schedules", "bills", "transfers"}:
            raise ValueError("current billing snapshot required")
        self.schedules, self.bills, self.transfers = (
            deepcopy(state[key]) for key in ("schedules", "bills", "transfers")
        )
        self.check()

    def check(self):
        seen = set()
        for key, bill in self.bills.items():
            if key != bill["bill_id"] or not 0 <= bill["remaining"] <= bill["amount"]:
                raise ValueError("invalid bill balance")
            if (bill["status"] == "paid") != (bill["remaining"] == 0):
                raise ValueError("bill state differs from balance")
            paid = 0
            for ref in bill["transfers"]:
                if ref in seen or ref not in self.transfers:
                    raise ValueError("a payment cannot discharge multiple bills")
                seen.add(ref)
                paid += self.transfers[ref]["amount"] - self.transfers[ref]["refunded"]
            if round(paid + bill["remaining"], 2) != bill["amount"]:
                raise ValueError("bill balance differs from payments")
        for key, row in self.transfers.items():
            if key != row["ref"] or not 0 <= row["refunded"] <= row["amount"]:
                raise ValueError("invalid transfer identity or refund balance")

        reversed_totals = {}
        for row in self.transfers.values():
            if row["reversal_of"]:
                ref = row["reversal_of"]
                reversed_totals[ref] = round(reversed_totals.get(ref, 0) + row["amount"], 2)
        for ref, amount in reversed_totals.items():
            original = self._refund_original(ref)
            if amount > original["amount"] or amount != original["refunded"]:
                raise ValueError("reversal differs from the original payment limit")
