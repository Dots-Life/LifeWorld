"""Authoritative accounts, payment postings, funding sources, and refunds.

Kernel command plans validate ordinary payments and insured medical charges;
owned event reducers apply them and publish the resulting payment facts. Apps
use authorized capabilities rather than writing balances. Conditional transfers
require fixed instructions and finite, explicitly delegated provider funding.
"""

from __future__ import annotations

from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timedelta
import math
from typing import Any

from ..core.base_system import BaseSystem
from ..core.business_truth import (
    BusinessLifecycle,
    BusinessProjection,
    BusinessRecordContract,
    scalar_field,
    BusinessStateEffect,
    command_trigger,
)
from ..core.events import CATEGORY_SYSTEM, Event, SystemEvents, UserEvents
from ..kernel import CommandPlan, CommandRejected
from .payment_instructions import PaymentInstructionBook, INSTRUCTION_RECORD
from .billing import BillingBook
from .payment_results import PaymentResults, PAYMENT_RESULT_RECORD
from .metered_billing import MeteredBillingBook
from .debt import DebtBook
from .billing_records import BILLING_RECORDS
from .life_records import METER, DEBT


class PaymentSystem(BaseSystem):
    """Authoritative accounts, payment authorization, insurance, and ledger."""

    name = "payments"
    business_records = (
        *BILLING_RECORDS,
        PAYMENT_RESULT_RECORD,
        METER,
        DEBT,
        INSTRUCTION_RECORD,
        BusinessRecordContract(
            "payments.settlement",
            "payment_ref",
            (
                scalar_field("amount", "scalar.number"),
                # The unit belongs in the record, not in a truth's name. A
                # settlement summed in yuan and compared against a budget in
                # cents passes a hundredfold overspend, and nothing about either
                # field says which is which.
                scalar_field("amount_cents", "scalar.integer"),
                # An ISO timestamp, which is what the ledger has always
                # written. Declaring it an integer made every settlement fail
                # projection validation -- invisible until a truth actually read
                # this record, because the check only runs on real rows.
                scalar_field("at", "scalar.text"),
                scalar_field("merchant", "scalar.identifier"),
                scalar_field("method", "scalar.text"),
                scalar_field("payment_ref", "scalar.identifier"),
                scalar_field("status", "scalar.state"),
                scalar_field("user", "scalar.identifier"),
            ),
            BusinessLifecycle(
                "status",
                ("posted", "refunded"),
                ("posted",),
                ("refunded",),
                (
                    BusinessStateEffect(
                        command_trigger("payment.authorize"), "", "posted", False
                    ),
                    BusinessStateEffect(
                        command_trigger("payment.refund"), "posted", "refunded", False
                    ),
                ),
            ),
            (
                BusinessProjection(
                    "payment.settlements.read",
                    "settlements[]",
                    (
                        "amount",
                        "amount_cents",
                        "at",
                        "merchant",
                        "method",
                        "payment_ref",
                        "status",
                        "user",
                    ),
                ),
            ),
        ),
    )

    def __init__(self, ctx):
        super().__init__(ctx)
        # accounts[user_id] = {bank_balance, credit_limit, credit_used,
        #                      insurance_quota, insurance_used}
        self.accounts: dict[str, dict[str, Any]] = {}
        self.ledger: list[dict[str, Any]] = []
        self._postings_by_user = {}
        self._postings_by_ref = {}
        self.settlements: dict[str, dict[str, Any]] = {}
        self.instruction_book = PaymentInstructionBook(self)
        self.billing_book = BillingBook(self)
        self.result_view = PaymentResults(self)
        self.meter_book = MeteredBillingBook(self)
        self.debt_book = DebtBook(self)

    def register(self) -> None:
        # Priority 0: payments decide before other systems commit side effects.
        self.ctx.bus.subscribe(
            UserEvents.PAYMENT_INITIATED,
            self._on_payment,
            subscriber_name=self.name,
            priority=0,
        )
        self.ctx.bus.subscribe(
            UserEvents.INSURANCE_CLAIM,
            self._on_insurance_claim,
            subscriber_name=self.name,
            priority=0,
        )
        self.ctx.bus.subscribe(
            "PaymentRefundRequested",
            self._on_refund,
            subscriber_name=self.name,
            priority=0,
        )
        self.instruction_book.register()
        self.billing_book.register()
        self.meter_book.register()
        self.debt_book.register()
        self.ctx.kernel.registry.register_invariant(
            "payment_balances", self._check_invariants
        )
        registry = self.ctx.kernel.registry
        registry.evidence.register(
            "payment",
            self.payment_evidence,
            fields={
                "direction": "string",
                "amount": "number",
                "currency": "string",
                "status": "string",
            },
        )
        registry.register_command("payment.authorize", self._plan_authorize)
        registry.register_command(
            "payment.insurance_claim.submit", self._plan_insurance_claim
        )
        registry.register_command("payment.refund", self._plan_refund)
        registry.register_command(
            "payment.reservation.refund", self._plan_reservation_refund
        )
        registry.register_query("payment.account.read", self._query_account)
        registry.register_query("payment.funding_account.read", self._query_funding_account)
        registry.register_query("payment.transactions.read", self._query_transactions)
        registry.register_query('payment.statement.read', self._query_statement)
        registry.register_query("payment.transaction.read", self._query_transaction)
        registry.register_query("payment.audit.read", self._query_audit)
        registry.register_query("payment.settlements.read", self._query_settlements)
        registry.register_query("payment.results.read", self.result_view.read)

    def payment_evidence(self, ref, version):
        row = self.instruction_book.instructions.get(ref)
        if row is None or version != 1:
            return None
        return dict(
            subject_ref=row["user"],
            issuer_ref=row["provider_ref"],
            current_version=1,
            valid=row["status"] == "posted"
            and ref in self.settlements
            and self.billing_book.instruction_refunded(ref) == 0,
            claims={
                key: row[key] for key in ("direction", "amount", "currency", "status")
            },
        )

    @staticmethod
    def _money(value, *, code="invalid_amount", positive=False):
        if type(value) not in {int, float} or not math.isfinite(value) or value < 0:
            raise CommandRejected(code, "money must be a finite nonnegative number")
        amount = round(value, 2)
        if positive and amount <= 0:
            raise CommandRejected(
                code, "money must be positive after rounding to account precision"
            )
        return amount

    def _unused_payment_reference(self, value):
        if type(value) is not str or not value or value != value.strip():
            raise CommandRejected(
                "payment_reference_required", "an exact payment reference is required"
            )
        if (
            value in self.settlements
            or value in self.instruction_book.instructions
            or value in self.billing_book.transfers
        ):
            raise CommandRejected(
                "payment_already_posted", "this payment reference was already posted"
            )
        return value

    @staticmethod
    def _insurance_split(account, amount, copay_rate):
        quota = round(
            max(0.0, account["insurance_quota"] - account["insurance_used"]), 2
        )
        covered = round(min(amount * (1 - copay_rate), quota), 2)
        return covered, round(amount - covered, 2)

    def _plan_authorize(self, command):
        payload = command.payload
        amount = self._money(payload.get("amount"), positive=True)
        max_amount = float(command.authorization.get("max_amount", float("inf")))
        if amount > max_amount:
            raise CommandRejected("payment_limit_exceeded", "payment exceeds app limit")
        account = self.get_account(command.actor_ref)
        available = (
            0
            if not account
            else round(
                account["bank_balance"]
                + account["credit_limit"]
                - account["credit_used"],
                2,
            )
        )
        if available < amount:
            raise CommandRejected(
                "insufficient_funds", "available funds are insufficient"
            )
        merchant = str(payload.get("merchant", "")).strip()
        if not merchant:
            raise CommandRejected("invalid_merchant", "merchant is required")
        ref = self._unused_payment_reference(payload.get("ref"))
        return CommandPlan(
            {"status": "authorized", "amount": amount, "merchant": merchant},
            (
                Event(
                    UserEvents.PAYMENT_INITIATED,
                    {
                        "user": command.actor_ref,
                        "amount": amount,
                        "merchant": merchant,
                        "ref": ref,
                    },
                    command.source,
                    "user",
                ),
            ),
            changed_refs=(
                f"account:{command.actor_ref}",
                f"payment:{ref or command.command_id}",
            ),
        )

    def plan_business_payment(self, command, *, amount, merchant, ref):
        """Compose a business-authorized debit through the money owner's checks."""
        return self._plan_authorize(
            replace(
                command,
                payload={
                    "amount": amount,
                    "merchant": merchant,
                    "ref": ref,
                },
            )
        )

    def _plan_insurance_claim(self, command):
        payload = command.payload
        amount = self._money(
            payload.get("amount"), code="invalid_claim_amount", positive=True
        )
        max_amount = float(command.authorization.get("max_amount", float("inf")))
        if amount <= 0 or amount > max_amount:
            raise CommandRejected(
                "invalid_claim_amount", "insurance claim amount is invalid"
            )
        merchant = str(payload.get("merchant", "")).strip()
        if not merchant:
            raise CommandRejected("invalid_merchant", "merchant is required")
        copay_rate = payload.get("copay_rate", 0.1)
        if (
            type(copay_rate) not in {int, float}
            or not math.isfinite(copay_rate)
            or not 0 <= copay_rate <= 1
        ):
            raise CommandRejected(
                "invalid_copay_rate", "copay rate must be between zero and one"
            )
        account = self.get_account(command.actor_ref)
        if account is None:
            raise CommandRejected("account_not_found", "payment account is unavailable")
        covered, copay = self._insurance_split(account, amount, copay_rate)
        available = round(
            account["bank_balance"] + account["credit_limit"] - account["credit_used"],
            2,
        )
        if available < copay:
            raise CommandRejected(
                "insufficient_funds", "available funds are insufficient"
            )
        ref = self._unused_payment_reference(payload.get("ref"))
        return CommandPlan(
            {
                "status": "settled",
                "amount": amount,
                "covered": round(covered, 2),
                "copay": round(copay, 2),
            },
            (
                Event(
                    UserEvents.INSURANCE_CLAIM,
                    {
                        "user": command.actor_ref,
                        "amount": amount,
                        "copay_rate": copay_rate,
                        "merchant": merchant,
                        "ref": ref,
                    },
                    command.source,
                    "user",
                ),
            ),
            changed_refs=(
                f"account:{command.actor_ref}",
                f"payment:{ref or command.command_id}",
            ),
        )

    def _plan_reservation_refund(self, command):
        """Refund a cancelled reservation against its original posted ledger."""
        rid = str(command.payload.get("reservation_id", ""))
        reservations = self.ctx.get_system("reservations")
        reservation = reservations.reservations.get(rid)
        if not reservation or reservation["status"] != "cancelled":
            raise CommandRejected(
                "refund_reservation_unavailable", "cancelled reservation required"
            )
        owner = reservations.resources[reservation["resource_id"]]["owner_ref"]
        beneficiary = reservation["user"]
        delegated = command.authorization.get("_actor_organization_ref", "")
        if command.actor_ref not in {owner, beneficiary} and delegated != owner:
            raise CommandRejected(
                "refund_not_authorized", "reservation party authorization required"
            )
        entries = self._postings_by_ref.get((beneficiary, rid), ())
        paid = -sum(min(float(row["amount"]), 0.0) for row in entries)
        refunded = sum(
            float(row["amount"]) for row in entries if row["method"] == "refund"
        )
        remaining = round(paid - refunded, 2)
        if remaining <= 0:
            # A free or already fully refunded booking has no outstanding funds.
            return CommandPlan(
                {"status": "settled", "reservation_id": rid, "amount": 0.0},
                changed_refs=(),
            )
        amount = command.payload.get("amount", remaining)
        if (
            type(amount) not in {int, float}
            or not math.isfinite(amount)
            or amount <= 0
            or round(amount, 2) > remaining
        ):
            raise CommandRejected(
                "refund_exceeds_payment", "refund must be within remaining paid amount"
            )
        plan = self.plan_business_refund(
            command, user=beneficiary, ref=rid, amount=amount
        )
        return replace(
            plan,
            result={
                "status": "refunded",
                "reservation_id": rid,
                "amount": round(amount, 2),
            },
        )

    def refund_balance(self, user: str, ref: str) -> dict[str, Any]:
        entries = [row for row in self._postings_by_ref.get((user, ref), ())]
        debits = [row for row in entries if row["amount"] < 0]
        paid = round(-sum(row["amount"] for row in debits), 2)
        refunded = round(
            sum(row["amount"] for row in entries if row["method"] == "refund"), 2
        )
        return {
            "payment_ref": ref,
            "user": user,
            "paid": paid,
            "refunded": refunded,
            "remaining": round(paid - refunded, 2),
            "merchant": debits[0]["merchant"] if debits else "",
        }

    def plan_business_refund(self, command, *, user: str, ref: str, amount: float):
        """Owner-only composition: the calling domain authorizes the business reason.

        Every caller must establish cancellation or a recorded accepted remedy.
        Monetary provenance and caps are always enforced here, including two
        refunds in separate requests and mixed bank/credit original payments.
        """
        if (
            ref in self.instruction_book.instructions
            or ref in self.billing_book.transfers
        ):
            raise CommandRejected(
                "instruction_refund_requires_transfer",
                "funded transfers require a separately authorized reverse transfer",
            )
        balance = self.refund_balance(user, ref)
        if balance["paid"] <= 0:
            raise CommandRejected(
                "original_payment_not_found", "original payment was not found"
            )
        if type(amount) not in {int, float} or not math.isfinite(amount) or amount <= 0:
            raise CommandRejected(
                "invalid_refund", "refund amount must be positive and finite"
            )
        amount = self._money(amount, code="invalid_refund", positive=True)
        if amount > balance["remaining"]:
            raise CommandRejected(
                "refund_exceeds_payment", "refund exceeds remaining original payment"
            )
        limit = float(command.authorization.get("max_amount", float("inf")))
        if amount > limit:
            raise CommandRejected(
                "refund_limit_exceeded", "refund exceeds authorization"
            )
        return CommandPlan(
            {
                "status": "refunded",
                "amount": amount,
                "user": user,
                "payment_ref": ref,
                "remaining": round(balance["remaining"] - amount, 2),
            },
            (
                Event(
                    "PaymentRefundRequested",
                    {
                        "user": user,
                        "amount": amount,
                        "merchant": balance["merchant"],
                        "ref": ref,
                    },
                    "system:payments",
                    CATEGORY_SYSTEM,
                ),
            ),
            changed_refs=(f"account:{user}", f"payment:{ref}"),
        )

    def _plan_refund(self, command):
        payload = command.payload
        ref = str(payload.get("ref", "")).strip()
        user = str(payload.get("beneficiary_ref") or command.actor_ref)
        if user != command.actor_ref:
            raise CommandRejected(
                "refund_beneficiary_not_authorized",
                "use the owning business refund command",
            )
        order = self.ctx.get_system("orders").get(ref)
        reservation = self.ctx.get_system("reservations").reservations.get(ref)
        cancelled = any(
            row and row.get("user") == user and row.get("status") == "cancelled"
            for row in (order, reservation)
        )
        if not cancelled:
            raise CommandRejected(
                "refund_not_authorized",
                "refund requires an approved business cancellation or remedy",
            )
        balance = self.refund_balance(user, ref)
        if str(payload.get("merchant", "")) != balance["merchant"]:
            raise CommandRejected(
                "refund_merchant_mismatch", "merchant differs from the original payment"
            )
        if order and order["status"] == "cancelled":
            amount = payload.get("amount")
            entitled = round(order["refund_entitlement"] - balance["refunded"], 2)
            if (
                type(amount) not in {int, float}
                or not math.isfinite(amount)
                or amount > entitled
            ):
                raise CommandRejected(
                    "refund_exceeds_payment",
                    "refund exceeds the authorized cancellation amount",
                )
        return self.plan_business_refund(
            command, user=user, ref=ref, amount=payload.get("amount")
        )

    def _query_account(self, payload, actor_ref, resource_ref, constraints):
        del payload, resource_ref, constraints
        account = deepcopy(self.get_account(actor_ref))
        if account:
            account["credit_available"] = (
                account["credit_limit"] - account["credit_used"]
            )
            account["insurance_quota_remaining"] = (
                account["insurance_quota"] - account["insurance_used"]
            )
        return {"account": account}

    def _query_funding_account(self, payload, actor_ref, resource_ref, constraints):
        if resource_ref != 'account:'+actor_ref:
            raise CommandRejected('account_scope_violation','付款账户与当前机构不匹配。')
        value=self.funding_accounts.get(actor_ref)
        return {'account':None if value is None else {k:deepcopy(value[k]) for k in
            ('organization_ref','name','balance','currency')}}

    def _query_transactions(self, payload, actor_ref, resource_ref, constraints):
        del resource_ref, constraints
        limit = max(1, min(100, int(payload.get("limit", 20))))
        return {
            "transactions": [
                self._public_posting(row)
                for row in self._postings_by_user.get(actor_ref, ())[-limit:]
            ]
        }

    def _query_statement(self, payload, actor_ref, resource_ref, constraints):
        if resource_ref!='account:'+actor_ref or actor_ref not in self.accounts:
            raise CommandRejected('account_unavailable','未找到您的银行账户。')
        try:
            start=datetime.fromisoformat(payload['start_at']);end=datetime.fromisoformat(payload['end_at'])
            if start.tzinfo is None or end.tzinfo is None:raise ValueError('timezone')
        except (TypeError,ValueError) as error:
            raise CommandRejected('statement_period','请选择明确的查询起止时间。') from error
        now=datetime.fromisoformat(self.ctx.clock.iso())
        if end<start or end>now or end-start>timedelta(days=366):
            raise CommandRejected('statement_period','请选择截至当前时间、一年以内的查询期间。')
        history=[(r,datetime.fromisoformat(r['at']),round(r['bank_amount']*100)*(1 if r['amount']>0 else -1))
            for r in self._postings_by_user.get(actor_ref,())]
        selected=[(r,at,amount) for r,at,amount in history if start<=at<=end and amount]
        if len(selected)>2000:
            raise CommandRejected('statement_too_large','所选期间超过2000笔交易，请缩短期间后分次查询。')
        opening=round(self.accounts[actor_ref]['bank_balance']*100)-sum(amount for _,at,amount in history if at>=start)
        running=opening;rows=[]
        for r,at,amount in selected:
            running+=amount
            rows.append(dict(reference=r['ref'],posted_at=at.isoformat(),counterparty=r['merchant'],
                amount_cents=amount,balance_cents=running,entry_type=self._public_posting(r)['entry_type']))
        return dict(start_at=start.isoformat(),end_at=end.isoformat(),opening_cents=opening,closing_cents=running,
            currency=self.accounts[actor_ref]['currency'],transactions=rows)

    def _public_posting(self, row):
        """Posting direction is not an economic classification of income.

        Only an actual reverse settlement is a refund. Incoming transfers and
        institutional payouts must not be relabelled merely because positive.
        """
        value = deepcopy(row)
        transfer = self.billing_book.transfers.get(row["ref"])
        reversal = transfer["reversal_of"] if transfer else ""
        if row["method"] == "refund":
            kind, reversal = "refund", row["ref"]
        elif reversal:
            kind = "refund" if row["amount"] > 0 else "refund_debit"
        elif row["method"] == "transfer_credit":
            kind = "transfer_in"
        elif row["method"] == "transfer_debit":
            kind = "transfer_out"
        elif row["method"] == "instruction_credit":
            kind = "credit"
        else:
            kind = "payment"
        value.update(entry_type=kind, reversal_of=reversal, status="posted")
        return value

    def _query_transaction(self, payload, actor_ref, resource_ref, constraints):
        # Search by the actual reference across the owner's entire history,
        # retaining both original and reverse postings with the same reference.
        return {
            "transactions": [
                self._public_posting(row)
                for row in self._postings_by_ref.get(
                    (actor_ref, payload["payment_ref"]), ()
                )
            ]
        }

    def _query_audit(self, payload, actor_ref, resource_ref, constraints):
        return {"transactions": self.get_transactions(actor_ref)}

    def _query_settlements(self, payload, actor_ref, resource_ref, constraints):
        del resource_ref, constraints
        payment_ref = str(payload.get("payment_ref", "")).strip()
        candidates = (
            ([self.settlements[payment_ref]] if payment_ref in self.settlements else [])
            if payment_ref
            else self.settlements.values()
        )
        rows = [deepcopy(value) for value in candidates if value["user"] == actor_ref]
        return {"settlements": rows}

    # ---- data gen / queries ----

    def define_account(
        self,
        user_id: str,
        bank_balance: float = 0.0,
        credit_limit: float = 0.0,
        insurance_quota: float = 0.0,
        *,
        currency: str = "CNY",
        attributes: dict[str, Any] | None = None,
    ) -> None:
        self.accounts[user_id] = {
            "bank_balance": self._money(bank_balance, code="invalid_account_amount"),
            "credit_limit": self._money(credit_limit, code="invalid_account_amount"),
            "credit_used": 0.0,
            "insurance_quota": self._money(
                insurance_quota, code="invalid_account_amount"
            ),
            "insurance_used": 0.0,
            "currency": currency,
            "attributes": deepcopy(attributes or {}),
        }

    @property
    def funding_accounts(self):
        return self.instruction_book.funding_accounts

    def define_funding_account(self, **row):
        self.instruction_book.define_funding_account(**row)

    def get_account(self, user_id: str) -> dict[str, float] | None:
        return self.accounts.get(user_id)

    def get_balance(self, user_id: str) -> float:
        acc = self.accounts.get(user_id)
        return acc["bank_balance"] if acc else 0.0

    def get_transactions(self, user_id: str) -> list[dict[str, Any]]:
        return deepcopy(self._postings_by_user.get(user_id, []))

    def append_posting(self, row):
        """Append authoritative history and its rebuildable access indexes together."""
        self.ledger.append(row)
        self._index_posting(row)

    def _index_posting(self, row):
        self._postings_by_user.setdefault(row["user"], []).append(row)
        self._postings_by_ref.setdefault((row["user"], row["ref"]), []).append(row)

    def _rebuild_posting_indexes(self):
        self._postings_by_user, self._postings_by_ref = {}, {}
        for row in self.ledger:
            self._index_posting(row)

    # ---- handlers ----

    def _on_payment(self, event: Event) -> None:
        self._charge(
            user=event.payload.get("user"),
            amount=float(event.payload.get("amount", 0)),
            merchant=event.payload.get("merchant", "unknown"),
            ref=event.payload.get("ref"),
        )

    def _charge(self, user: str, amount: float, merchant: str, ref: str | None) -> None:
        acc = self.accounts.get(user)
        if acc is None or amount <= 0:
            return
        bank_before, credit_before = acc["bank_balance"], acc["credit_used"]
        method = self._debit(acc, amount)
        if method is None:
            self._publish(
                Event(
                    type=SystemEvents.BALANCE_INSUFFICIENT,
                    payload={
                        "user": user,
                        "amount": amount,
                        "merchant": merchant,
                        "available": acc["bank_balance"]
                        + acc["credit_limit"]
                        - acc["credit_used"],
                    },
                    source=f"system:{self.name}",
                    category="system",
                )
            )
            return
        self._record(
            user,
            -amount,
            merchant,
            method,
            ref,
            bank_amount=bank_before - acc["bank_balance"],
            credit_amount=acc["credit_used"] - credit_before,
        )
        self._publish(
            Event(
                type=SystemEvents.PAYMENT_COMPLETED,
                payload={
                    "user": user,
                    "amount": amount,
                    "merchant": merchant,
                    "method": method,
                    "balance_after": acc["bank_balance"],
                    "credit_used": acc["credit_used"],
                    "ref": ref,
                },
                source=f"system:{self.name}",
                category="system",
            )
        )

    @staticmethod
    def _debit(acc: dict[str, float], amount: float) -> str | None:
        available_credit = acc["credit_limit"] - acc["credit_used"]
        if round(acc["bank_balance"] + available_credit, 2) < amount:
            return None
        bank_used = min(acc["bank_balance"], amount)
        credit_used = amount - bank_used
        acc["bank_balance"] = round(acc["bank_balance"] - bank_used, 2)
        acc["credit_used"] = round(acc["credit_used"] + credit_used, 2)
        if bank_used and credit_used:
            return "bank+credit"
        return "bank" if bank_used else "credit"

    def _on_refund(self, event: Event) -> None:
        user = event.payload.get("user")
        amount = float(event.payload.get("amount", 0))
        acc = self.accounts.get(user)
        if acc is None or amount <= 0:
            return
        ref = event.payload["ref"]
        entries = [row for row in self._postings_by_ref.get((user, ref), ())]
        credit_paid = sum(
            row.get("credit_amount", 0) for row in entries if row["amount"] < 0
        )
        credit_returned = sum(
            row.get("credit_amount", 0) for row in entries if row["method"] == "refund"
        )
        credit_refund = min(
            amount, max(0, credit_paid - credit_returned), acc["credit_used"]
        )
        acc["credit_used"] = round(acc["credit_used"] - credit_refund, 2)
        bank_refund = round(amount - credit_refund, 2)
        acc["bank_balance"] = round(acc["bank_balance"] + bank_refund, 2)
        self._record(
            user,
            amount,
            event.payload["merchant"],
            "refund",
            ref,
            bank_amount=bank_refund,
            credit_amount=credit_refund,
        )
        self._publish(
            Event(
                type=SystemEvents.PAYMENT_COMPLETED,
                payload={
                    "user": user,
                    "amount": amount,
                    "merchant": event.payload.get("merchant", "退款"),
                    "method": "refund",
                    "balance_after": acc["bank_balance"],
                },
                source=f"system:{self.name}",
                category="system",
            )
        )

    def _on_insurance_claim(self, event: Event) -> None:
        user = event.payload.get("user")
        total = float(event.payload.get("amount", 0))
        copay_rate = float(event.payload.get("copay_rate", 0.1))
        acc = self.accounts.get(user)
        if acc is None:
            return
        covered, copay = self._insurance_split(acc, total, copay_rate)
        bank_before, credit_before = acc["bank_balance"], acc["credit_used"]
        method = self._debit(acc, copay)
        if method is None:
            self._publish(
                Event(
                    type=SystemEvents.BALANCE_INSUFFICIENT,
                    payload={
                        "user": user,
                        "amount": copay,
                        "merchant": event.payload.get("merchant", "hospital"),
                        "available": acc["bank_balance"]
                        + acc["credit_limit"]
                        - acc["credit_used"],
                    },
                    source=f"system:{self.name}",
                    category="system",
                )
            )
            return
        acc["insurance_used"] = round(acc["insurance_used"] + covered, 2)
        self._record(
            user,
            -copay,
            event.payload.get("merchant", "hospital"),
            f"insurance+{method}" if copay else "insurance",
            event.payload.get("ref"),
            bank_amount=bank_before - acc["bank_balance"],
            credit_amount=acc["credit_used"] - credit_before,
        )
        self._publish(
            Event(
                type=SystemEvents.INSURANCE_USED,
                payload={
                    "user": user,
                    "covered": covered,
                    "copay": copay,
                    "quota_remaining": acc["insurance_quota"] - acc["insurance_used"],
                    "hospital": event.payload.get("merchant"),
                    "ref": event.payload.get("ref"),
                },
                source=f"system:{self.name}",
                category="system",
            )
        )

    def _record(
        self,
        user,
        amount,
        merchant,
        method,
        ref,
        *,
        bank_amount=None,
        credit_amount=0.0,
    ) -> None:
        posted_at = self.ctx.clock.iso()
        self.append_posting(
            {
                "user": user,
                "amount": amount,
                "currency": self.accounts[user]["currency"],
                "merchant": merchant,
                "method": method,
                "ref": ref,
                "at": posted_at,
                "at_sec": self.ctx.clock.seconds(),
                "event_store_position": self.ctx.kernel.event_store.position,
                "bank_amount": round(
                    abs(amount) if bank_amount is None else bank_amount, 2
                ),
                "credit_amount": round(credit_amount, 2),
            }
        )
        payment_ref = str(ref or "").strip()
        if payment_ref:
            previous = self.settlements.get(payment_ref, {})
            balance = self.refund_balance(user, payment_ref)
            is_refund = method == "refund"
            self.settlements[payment_ref] = {
                "payment_ref": payment_ref,
                "user": user,
                "amount": balance["paid"] if is_refund else abs(float(amount)),
                "amount_cents": round(
                    (balance["paid"] if is_refund else abs(float(amount))) * 100
                ),
                "merchant": merchant,
                "method": previous.get("method", method) if is_refund else method,
                "status": "refunded"
                if is_refund and balance["remaining"] == 0
                else "posted",
                "at": previous.get("at", posted_at) if is_refund else posted_at,
                "original_amount": balance["paid"] if is_refund else abs(float(amount)),
                "refunded_amount": balance["refunded"],
                "remaining_refundable": balance["remaining"],
                "updated_at": posted_at,
            }

    def _check_invariants(self) -> None:
        self.instruction_book.check_invariants()
        for user, account in self.accounts.items():
            if any(
                type(account[key]) not in {int, float}
                or not math.isfinite(account[key])
                for key in (
                    "bank_balance",
                    "credit_limit",
                    "credit_used",
                    "insurance_quota",
                    "insurance_used",
                )
            ):
                raise ValueError(f"nonfinite payment account for {user}")
            if account["bank_balance"] < 0:
                raise ValueError(f"negative bank balance for {user}")
            if not 0 <= account["credit_used"] <= account["credit_limit"]:
                raise ValueError(f"invalid credit usage for {user}")
            if not 0 <= account["insurance_used"] <= account["insurance_quota"]:
                raise ValueError(f"invalid insurance quota usage for {user}")

    # ---- snapshot ----



    def snapshot(self) -> dict[str, Any]:
        return {
            "accounts": self.accounts,
            "ledger": self.ledger,
            "settlements": self.settlements,
            "instruction_book": self.instruction_book.snapshot(),
            "billing_book": self.billing_book.snapshot(),
            "meter_book": self.meter_book.snapshot(),
            "debt_book": self.debt_book.snapshot(),
        }

    def restore(self, state: dict[str, Any]) -> None:
        if set(state) != {
            "accounts",
            "ledger",
            "settlements",
            "instruction_book",
            "billing_book",
            "meter_book",
            "debt_book",
        }:
            raise ValueError(
                "current payments snapshot with metered billing and debt books required"
            )
        self.accounts = deepcopy(state.get("accounts", {}))
        self.ledger = deepcopy(state.get("ledger", []))
        self._rebuild_posting_indexes()
        self.settlements = deepcopy(state["settlements"])
        self.instruction_book.restore(state["instruction_book"])
        self.billing_book.restore(state["billing_book"])
        self.meter_book.restore(state["meter_book"])
        self.debt_book.restore(state["debt_book"])
