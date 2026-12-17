"""Read-only business payment results derived from authoritative payment owners.

No second balance, payment status store, or package-defined paid flag exists here.
An order associates itself with an actual payment_ref; contracts own their known
milestone references. Queries preserve the underlying payer/payee visibility.
"""

from ..core.business_truth import (
    BusinessLifecycle,
    BusinessProjection,
    BusinessRecordContract,
    scalar_field,
)
from ..kernel import CommandRejected

FIELDS = {
    "payment_ref": "identifier",
    "source_kind": "text",
    "payer_ref": "identifier",
    "payee_ref": "identifier",
    "currency": "text",
    "amount": "number",
    "paid_amount": "number",
    "refunded_amount": "number",
    "net_paid_amount": "number",
    "status": "text",
    "reversal_of": "text",
    "contract_id": "text",
    "milestone_id": "text",
}
PAYMENT_RESULT_RECORD = BusinessRecordContract(
    "payments.result",
    "payment_ref",
    tuple(
        scalar_field(
            name,
            "scalar." + kind,
            optional=name in {"contract_id", "milestone_id", "reversal_of"},
        )
        for name, kind in sorted(FIELDS.items())
    ),
    BusinessLifecycle("", (), (), (), ()),
    (BusinessProjection("payment.results.read", "results[]", tuple(sorted(FIELDS))),),
)


class PaymentResults:
    name = "payments"

    def __init__(self, owner):
        self.owner = owner
        self.ctx = owner.ctx

    @staticmethod
    def row(ref, source, payer, payee, amount, currency, paid, refunded, reversal=""):
        paid, refunded = round(paid, 2), round(refunded, 2)
        return dict(
            payment_ref=ref,
            source_kind=source,
            payer_ref=payer,
            payee_ref=payee,
            amount=amount,
            currency=currency,
            paid_amount=paid,
            refunded_amount=refunded,
            net_paid_amount=round(paid - refunded, 2),
            status="not_required"
            if amount == 0
            else "unpaid"
            if paid == 0
            else "refunded"
            if refunded == paid
            else "partially_refunded"
            if refunded
            else "paid",
            reversal_of=reversal,
            contract_id="",
            milestone_id="",
        )

    def payment(self, ref, actor):
        transfer = self.owner.billing_book.transfers.get(ref)
        if transfer:
            if actor not in {transfer["payer_ref"], transfer["payee_ref"]}:
                return None
            return self.row(
                ref,
                "transfer",
                transfer["payer_ref"],
                transfer["payee_ref"],
                transfer["amount"],
                transfer["currency"],
                transfer["amount"],
                transfer["refunded"],
                transfer["reversal_of"],
            )
        instruction = self.owner.instruction_book.instructions.get(ref)
        if instruction:
            if actor not in {instruction["user"], instruction["provider_ref"]}:
                return None
            payer, payee = instruction["user"], instruction["provider_ref"]
            if instruction["direction"] == "provider_to_resident":
                payer, payee = payee, payer
            paid = instruction["amount"] if instruction["status"] == "posted" else 0
            value = self.row(
                ref,
                "instruction",
                payer,
                payee,
                instruction["amount"],
                instruction["currency"],
                paid,
                self.owner.billing_book.instruction_refunded(ref),
            )
            if not paid:
                value["status"] = instruction["status"]
            return value
        settlement = self.owner.settlements.get(ref)
        if not settlement or actor != settlement["user"]:
            return None
        account = self.owner.accounts[settlement["user"]]
        return self.row(
            ref,
            "settlement",
            settlement["user"],
            settlement["merchant"],
            settlement["amount"],
            account["currency"],
            settlement["amount"],
            settlement["refunded_amount"],
        )

    def read(self, payload, actor_ref, resource_ref, constraints):
        from ..authoring.contracts import capability

        capability("payment.results.read").validate_input(payload)
        ref, contract_id = payload.get("payment_ref"), payload.get("contract_id")
        if contract_id:
            if not self.ctx.has_system("contracts"):
                return {"results": []}
            contract = self.ctx.get_system("contracts").contracts.get(contract_id)
            if not contract or actor_ref not in contract["parties"]:
                return {"results": []}
            rows = []
            for milestone in contract["milestones"]:
                if actor_ref not in {milestone["payer_ref"], milestone["payee_ref"]}:
                    continue
                mid = str(milestone["milestone_id"])
                payment_ref = f"{contract_id}:{mid}"
                if ref and ref != payment_ref:
                    continue
                row = self.payment(payment_ref, actor_ref)
                if row:
                    if (
                        row["payer_ref"] != milestone["payer_ref"]
                        or row["payee_ref"] != milestone["payee_ref"]
                        or row["amount"] != milestone["amount"]
                        or row["reversal_of"]
                        or milestone["status"] != "completed"
                    ):
                        raise CommandRejected(
                            "payment_result_inconsistent",
                            "contract milestone and actual payment reference disagree",
                        )
                else:
                    row = self.row(
                        payment_ref,
                        "contract",
                        milestone["payer_ref"],
                        milestone["payee_ref"],
                        milestone["amount"],
                        milestone.get("currency", "CNY"),
                        0,
                        0,
                    )
                    if milestone["amount"] == 0:
                        row["status"] = "not_required"
                    elif milestone["status"] == "completed":
                        raise CommandRejected(
                            "payment_result_inconsistent",
                            "completed paid milestone has no visible payment",
                        )
                row.update(contract_id=contract_id, milestone_id=mid)
                rows.append(row)
            return {"results": rows}
        # The default projection contains actual payment records only. Explicit
        # contract queries additionally describe obligations not yet paid.
        refs = (
            {ref}
            if ref
            else set(self.owner.settlements)
            | set(self.owner.billing_book.transfers)
            | set(self.owner.instruction_book.instructions)
        )
        rows = [
            value
            for key in sorted(refs)
            if (value := self.payment(key, actor_ref)) is not None
        ]
        return {"results": rows}
