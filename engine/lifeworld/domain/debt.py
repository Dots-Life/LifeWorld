"""Finite cash loans with explicit simple-interest terms and actual repayments.

Accrual stores an integer numerator, so splitting time does not compound interest
or discard fractional cents. The existing payments ledger remains the cash truth.
"""

from copy import deepcopy
from ..kernel import CommandPlan, CommandRejected
from .signed_terms import signed_terms, validate_command, require_party

INTEREST_DENOMINATOR = 365 * 86400 * 10000


class DebtBook:
    name = "payments"

    def __init__(self, owner):
        self.owner, self.ctx = owner, owner.ctx
        self.debts = {}
        self._transfer_debts = {}

    def register(self):
        registry = self.ctx.kernel.registry
        for suffix, method in (
            ("open", self.open),
            ("accrue", self.accrue),
            ("repay", self.repay),
            ("mature", self.mature),
        ):
            registry.register_command("payment.debt." + suffix, method)
        registry.register_query("payment.debt.read", self.read)
        for name in ("DebtOpened", "DebtInterestAccrued", "DebtRepaid"):
            self.ctx.bus.subscribe(
                name, self.reduce, subscriber_name="payments", priority=0
            )
        registry.register_invariant("funded_debts", self.check)

    def event(self, name, **payload):
        return self.owner.billing_book.event(name, **payload)

    @staticmethod
    def rounded_interest(numerator):
        return (2 * numerator + INTEREST_DENOMINATOR) // (2 * INTEREST_DENOMINATOR)

    def interest_at(self, row, now):
        if now < row["accrued_through_sec"]:
            raise CommandRejected("terms_state", "interest cannot move backwards")
        return row["interest_numerator"] + row["principal_cents"] * row["terms"][
            "annual_rate_bps"
        ] * (now - row["accrued_through_sec"])

    def open(self, command):
        validate_command(command)
        p = command.payload
        terms = signed_terms(self.ctx, p["contract_id"], "loan")
        require_party(command, terms["lender_ref"])
        now = self.ctx.clock.seconds()
        if p["debt_id"] in self.debts or any(
            row["contract_id"] == p["contract_id"] for row in self.debts.values()
        ):
            raise CommandRejected(
                "terms_conflict", "one disbursement per accepted loan contract"
            )
        if terms["maturity_sec"] <= now:
            raise CommandRejected(
                "terms_state", "loan maturity must follow actual disbursement"
            )
        billing = self.owner.billing_book
        amount = terms["principal_cents"] / 100
        billing.limit(command, amount)
        transfer = billing._transfer_event(
            p["transfer_ref"],
            terms["lender_ref"],
            terms["borrower_ref"],
            amount,
            terms["currency"],
        )
        row = dict(
            **p,
            terms=terms,
            principal_cents=terms["principal_cents"],
            fee_cents=terms["origination_fee_cents"],
            interest_numerator=0,
            interest_paid_cents=0,
            accrued_through_sec=now,
            opened_at_sec=now,
            repayments=[],
            status="active",
        )
        return CommandPlan(
            dict(debt_id=p["debt_id"], status="active"),
            (transfer, self.event("DebtOpened", debt=row)),
            (
                billing.schedule(
                    "payment.debt.mature",
                    dict(debt_id=p["debt_id"]),
                    terms["maturity_sec"],
                    "debt-maturity:" + p["debt_id"],
                ),
            ),
            changed_refs=(
                "debt:" + p["debt_id"],
                "transfer:" + p["transfer_ref"],
                "account:" + terms["lender_ref"],
                "account:" + terms["borrower_ref"],
            ),
        )

    def get(self, command):
        validate_command(command)
        row = self.debts.get(command.payload["debt_id"])
        if not row:
            raise CommandRejected("terms_not_found", "known funded debt required")
        require_party(command, row["terms"]["borrower_ref"], row["terms"]["lender_ref"])
        return row

    def _accrual(self, row):
        now = self.ctx.clock.seconds()
        numerator = self.interest_at(row, now)
        return self.event(
            "DebtInterestAccrued",
            debt_id=row["debt_id"],
            at_sec=now,
            interest_numerator=numerator,
        )

    def accrue(self, command):
        row = self.get(command)
        event = self._accrual(row)
        events = (
            ()
            if row["status"] == "settled"
            or self.ctx.clock.seconds() == row["accrued_through_sec"]
            else (event,)
        )
        return CommandPlan(
            dict(
                debt_id=row["debt_id"],
                interest_cents=self.rounded_interest(
                    event.payload["interest_numerator"]
                )
                - row["interest_paid_cents"],
            ),
            events,
            changed_refs=("debt:" + row["debt_id"],) if events else (),
        )

    def mature(self, command):
        row = self.debts[command.payload["debt_id"]]
        if (
            command.source != "system:payments"
            or self.ctx.clock.seconds() < row["terms"]["maturity_sec"]
        ):
            raise CommandRejected(
                "terms_forbidden", "only the due maturity timer can settle interest"
            )
        return CommandPlan(
            events=() if row["status"] == "settled" else (self._accrual(row),),
            changed_refs=("debt:" + row["debt_id"],),
        )

    def repay(self, command):
        row = self.get(command)
        terms, p = row["terms"], command.payload
        require_party(command, terms["borrower_ref"])
        accrued = self._accrual(row)
        interest = (
            self.rounded_interest(accrued.payload["interest_numerator"])
            - row["interest_paid_cents"]
        )
        remaining = p["amount_cents"]
        if (
            row["status"] == "settled"
            or remaining > row["principal_cents"] + interest + row["fee_cents"]
        ):
            raise CommandRejected(
                "invalid_amount",
                "repayment must not exceed the actual outstanding components",
            )
        allocation = {}
        for key, owed in (
            ("fee_cents", row["fee_cents"]),
            ("interest_cents", interest),
            ("principal_cents", row["principal_cents"]),
        ):
            allocation[key] = min(remaining, owed)
            remaining -= allocation[key]
        billing = self.owner.billing_book
        billing.limit(command, p["amount_cents"] / 100)
        transfer = billing._transfer_event(
            p["transfer_ref"],
            terms["borrower_ref"],
            terms["lender_ref"],
            p["amount_cents"] / 100,
            terms["currency"],
        )
        status = (
            "settled"
            if p["amount_cents"] == row["principal_cents"] + interest + row["fee_cents"]
            else (
                "overdue"
                if self.ctx.clock.seconds() >= terms["maturity_sec"]
                else "active"
            )
        )
        return CommandPlan(
            dict(debt_id=p["debt_id"], status=status, allocation=allocation),
            (
                accrued,
                transfer,
                self.event(
                    "DebtRepaid",
                    debt_id=p["debt_id"],
                    transfer_ref=p["transfer_ref"],
                    allocation=allocation,
                    at_sec=self.ctx.clock.seconds(),
                ),
            ),
            changed_refs=(
                "debt:" + p["debt_id"],
                "transfer:" + p["transfer_ref"],
                "account:" + terms["borrower_ref"],
                "account:" + terms["lender_ref"],
            ),
        )

    def read(self, payload, actor_ref, resource_ref, constraints):
        row = self.debts.get(payload["debt_id"])
        if not row or actor_ref not in (
            row["terms"]["borrower_ref"],
            row["terms"]["lender_ref"],
        ):
            return {"debt": None}
        return {
            "debt": {
                **deepcopy(row),
                "interest_cents": self.rounded_interest(row["interest_numerator"])
                - row["interest_paid_cents"],
                "repayment_quote_at_sec": self.ctx.clock.seconds(),
                "quoted_interest_cents": self.rounded_interest(
                    self.interest_at(row, self.ctx.clock.seconds())
                )
                - row["interest_paid_cents"],
            }
        }

    def reduce(self, event):
        p = event.payload
        if event.type == "DebtOpened":
            row = deepcopy(p["debt"])
            self.debts[row["debt_id"]] = row
            self._transfer_debts[row["transfer_ref"]] = row["debt_id"]
            return
        row = deepcopy(self.debts[p["debt_id"]])
        if event.type == "DebtInterestAccrued":
            row["accrued_through_sec"] = p["at_sec"]
            row["interest_numerator"] = p["interest_numerator"]
        else:
            row["principal_cents"] -= p["allocation"]["principal_cents"]
            row["fee_cents"] -= p["allocation"]["fee_cents"]
            row["interest_paid_cents"] += p["allocation"]["interest_cents"]
            row["repayments"].append(deepcopy(p))
            self._transfer_debts[p["transfer_ref"]] = p["debt_id"]
        outstanding = (
            row["principal_cents"]
            + row["fee_cents"]
            + self.rounded_interest(row["interest_numerator"])
            - row["interest_paid_cents"]
        )
        row["status"] = (
            "settled"
            if outstanding == 0
            else (
                "overdue" if p["at_sec"] >= row["terms"]["maturity_sec"] else "active"
            )
        )
        self.debts[p["debt_id"]] = row

    def check(self):
        for row in self.debts.values():
            terms = row["terms"]
            original = self.owner.billing_book.transfers[row["transfer_ref"]]
            if (
                original["payer_ref"],
                original["payee_ref"],
                round(original["amount"] * 100),
                original["refunded"],
            ) != (
                terms["lender_ref"],
                terms["borrower_ref"],
                terms["principal_cents"],
                0,
            ):
                raise ValueError(
                    "loan principal must correspond to the actual disbursement"
                )
            paid = {"fee_cents": 0, "interest_cents": 0, "principal_cents": 0}
            for payment in row["repayments"]:
                transfer = self.owner.billing_book.transfers[payment["transfer_ref"]]
                if (
                    transfer["payer_ref"],
                    transfer["payee_ref"],
                    round(transfer["amount"] * 100),
                    transfer["refunded"],
                ) != (
                    terms["borrower_ref"],
                    terms["lender_ref"],
                    sum(payment["allocation"].values()),
                    0,
                ):
                    raise ValueError(
                        "loan repayment must correspond to an actual transfer"
                    )
                for key in paid:
                    paid[key] += payment["allocation"][key]
            if (
                row["principal_cents"] + paid["principal_cents"]
                != terms["principal_cents"]
                or row["fee_cents"] + paid["fee_cents"]
                != terms["origination_fee_cents"]
                or row["interest_paid_cents"] != paid["interest_cents"]
                or min(
                    row["principal_cents"],
                    row["fee_cents"],
                    self.rounded_interest(row["interest_numerator"])
                    - row["interest_paid_cents"],
                )
                < 0
            ):
                raise ValueError("loan components differ from their payments")

    def transfer_bound(self, ref):
        return ref in self._transfer_debts

    def _rebuild_index(self):
        self._transfer_debts = {
            ref: row["debt_id"]
            for row in self.debts.values()
            for ref in (
                row["transfer_ref"],
                *(p["transfer_ref"] for p in row["repayments"]),
            )
        }



    def snapshot(self):
        return deepcopy(self.debts)

    def restore(self, state):
        self.debts = deepcopy(state)
        self._rebuild_index()
