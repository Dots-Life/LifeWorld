"""Conditional transfers, as an internal component of the payments owner.

Business decisions only release an already authorized instruction. No amount,
principal or counterparty is taken from an async result. Organization funding
is finite, authored at build time, and never inferred from a provider's name.
"""

from copy import deepcopy

from ..authoring.schema import validate_value
from ..core.events import Event, CATEGORY_SYSTEM
from ..core.business_truth import (
    BusinessLifecycle,
    BusinessProjection,
    BusinessRecordContract,
    BusinessStateEffect,
    scalar_field,
    event_trigger,
)

from ..core.payment_contracts import (
    CREATE_SCHEMA,
    FUNDING_SCHEMA,
    INSTRUCTION_SCHEMA,
    TERMINAL,
)
from ..kernel import CommandEnvelope, CommandPlan, CommandRejected, ScheduleRequest


_INSTRUCTION_FIELDS = (
    scalar_field("action_ref", "scalar.text"),
    scalar_field("amount", "scalar.number"),
    scalar_field("app_id", "scalar.identifier"),
    scalar_field("currency", "scalar.text"),
    scalar_field("direction", "scalar.text"),
    scalar_field("expires_at_sec", "scalar.integer"),
    scalar_field("provider_ref", "scalar.identifier"),
    scalar_field("reason", "scalar.text"),
    scalar_field("ref", "scalar.identifier"),
    scalar_field("status", "scalar.state"),
    scalar_field("user", "scalar.identifier"),
)
INSTRUCTION_RECORD = BusinessRecordContract(
    "payments.instruction",
    "ref",
    _INSTRUCTION_FIELDS,
    BusinessLifecycle(
        "status",
        tuple(sorted(("waiting", *TERMINAL))),
        ("waiting",),
        tuple(sorted(TERMINAL)),
        (
            BusinessStateEffect(
                event_trigger("PaymentInstructionCreated"), "", "waiting", False
            ),
            *(
                BusinessStateEffect(
                    event_trigger("PaymentInstructionFinished"),
                    "waiting",
                    status,
                    False,
                )
                for status in sorted(TERMINAL)
            ),
        ),
    ),
    (
        BusinessProjection(
            "payment.instruction.read",
            "instruction",
            tuple(field.name for field in _INSTRUCTION_FIELDS),
        ),
    ),
)


class PaymentInstructionBook:
    name = "payments"

    def __init__(self, owner):
        self.owner = owner
        self.ctx = owner.ctx
        self.funding_accounts = {}
        self.instructions = {}
        self.by_action = {}

    def register(self):
        registry = self.ctx.kernel.registry
        registry.register_command("payment.instruction.create", self.plan_create)
        registry.register_command("payment.instruction.cancel", self.plan_cancel)
        registry.register_command("payment.instruction.expire", self.plan_expire)
        registry.register_query("payment.instruction.read", self.query)
        for name, handler in (
            ("PaymentInstructionCreated", self.on_created),
            ("PaymentInstructionFinished", self.on_finished),
            ("AsyncActionResolved", self.on_resolved),
            ("AsyncActionChanged", self.on_action_changed),
        ):
            self.ctx.bus.subscribe(
                name, handler, subscriber_name="payments", priority=0
            )

    @staticmethod
    def exact(value):
        return type(value) is str and bool(value) and value == value.strip()

    def define_funding_account(self, **row):
        validate_value(row, FUNDING_SCHEMA, path="payment_funding_account")
        ref = row["organization_ref"]
        if not self.exact(ref) or ref in self.funding_accounts:
            raise ValueError(
                "funding account requires an unused exact organization identity"
            )
        delegates = row["payout_delegates"]
        names = [item["app_id"] for item in delegates]
        if len(names) != len(set(names)) or any(
            not self.exact(name) or any(c in name for c in "*?[]") for name in names
        ):
            raise ValueError("payout delegates require unique exact App identities")
        row = deepcopy(row)
        row["balance"] = self.owner._money(row["balance"])
        for delegate in row["payout_delegates"]:
            delegate["max_amount"] = self.owner._money(
                delegate["max_amount"], positive=True
            )
        self.funding_accounts[ref] = row

    def _app(self, command):
        if not command.source.startswith("app:") or not self.exact(command.source[4:]):
            raise CommandRejected(
                "instruction_principal_required",
                "an authenticated App principal is required",
            )
        return command.source[4:]

    def _validate(self, value, schema):
        try:
            validate_value(value, schema, path="payment_instruction")
        except ValueError as exc:
            raise CommandRejected("invalid_instruction", str(exc)) from exc

    def plan_create(self, command):
        p = command.payload
        self._validate(p, CREATE_SCHEMA)
        app = self._app(command)
        ref = p["ref"]
        if (
            len(p["accepted_statuses"]) != len(set(p["accepted_statuses"]))
            or not self.exact(ref)
            or any(not self.exact(v) for v in p["accepted_statuses"])
        ):
            raise CommandRejected(
                "invalid_instruction", "exact identities are required"
            )
        if ref in self.instructions or ref in self.owner.settlements or ref in self.owner.billing_book.transfers:
            raise CommandRejected(
                "instruction_exists", "payment reference already used"
            )
        amount = self.owner._money(p["amount"], positive=True)
        limit = command.authorization.get("max_amount")
        if limit is None or amount > self.owner._money(limit):
            raise CommandRejected(
                "payment_limit_exceeded",
                "an explicit sufficient App amount limit is required",
            )
        user = command.actor_ref
        account = self.owner.get_account(user)
        fund = self.funding_accounts.get(p["provider_ref"])
        if not account or not fund:
            raise CommandRejected(
                "account_not_found",
                "both resident and provider funding accounts are required",
            )
        if account["currency"] != p["currency"] or fund["currency"] != p["currency"]:
            raise CommandRejected(
                "currency_mismatch",
                "transfer accounts must use the same supported currency",
            )
        if p["direction"] == "provider_to_resident":
            delegates = {
                item["app_id"]: item["max_amount"] for item in fund["payout_delegates"]
            }
            if app not in delegates or amount > delegates[app]:
                raise CommandRejected(
                    "payout_not_authorized",
                    "provider has not delegated this payout amount to the App",
                )
        now = self.ctx.clock.seconds()
        if p["expires_at_sec"] <= now:
            raise CommandRejected(
                "instruction_expired", "authorization must expire in the future"
            )
        if p["action_ref"]:
            action = self.ctx.async_queue.get(p["action_ref"])
            if (
                not action
                or action.app_id != app
                or action.user_ref != user
                or action.status != "pending"
            ):
                raise CommandRejected(
                    "action_unavailable",
                    "a pending action owned by this App and resident is required",
                )
            if not p["accepted_statuses"] or p["action_ref"] in self.by_action:
                raise CommandRejected(
                    "action_already_bound",
                    "one instruction and explicit decision statuses required per action",
                )
        elif p["accepted_statuses"]:
            raise CommandRejected(
                "invalid_instruction",
                "an immediate instruction cannot have decision conditions",
            )
        row = {
            **deepcopy(p),
            "amount": amount,
            "app_id": app,
            "user": user,
            "created_at_sec": now,
            "status": "waiting",
            "reason": "",
            "finished_at_sec": None,
        }
        events = [self.event("PaymentInstructionCreated", {"instruction": row})]
        schedules = ()
        result = deepcopy(row)
        if p["action_ref"]:
            schedules = (
                ScheduleRequest(
                    due_sec=p["expires_at_sec"],
                    owner_system="payments",
                    command=CommandEnvelope(
                        "payment.instruction.expire",
                        {"ref": ref},
                        source="system:payments",
                    ),
                    dedupe_key="payment-instruction-expire:" + ref,
                ),
            )
        else:
            status, reason = self.funding_outcome(row)
            result.update(status=status, reason=reason, finished_at_sec=now)
            events.append(self.finished(row, status, reason))
        return CommandPlan(
            {"instruction": result},
            tuple(events),
            schedules,
            changed_refs=("payment-instruction:" + ref,),
        )

    def _owned(self, command):
        row = self.instructions.get(command.payload.get("ref"))
        if (
            not row
            or row["user"] != command.actor_ref
            or row["app_id"] != self._app(command)
        ):
            raise CommandRejected(
                "instruction_unavailable",
                "instruction is not owned by this App and resident",
            )
        return row

    def plan_cancel(self, command):
        row = self._owned(command)
        if row["status"] != "waiting":
            raise CommandRejected(
                "instruction_terminal", "a terminal instruction cannot be revoked"
            )
        return CommandPlan(
            {"ref": row["ref"], "status": "cancelled"},
            (self.finished(row, "cancelled", "authorization_revoked"),),
            changed_refs=("payment-instruction:" + row["ref"],),
        )

    def plan_expire(self, command):
        row = self.instructions.get(command.payload["ref"])
        if (
            not row
            or row["status"] != "waiting"
            or self.ctx.clock.seconds() < row["expires_at_sec"]
        ):
            return CommandPlan()
        return CommandPlan(
            events=(self.finished(row, "expired", "authorization_expired"),)
        )

    def query(self, payload, actor_ref, resource_ref, constraints):
        del resource_ref, constraints
        row = self.instructions.get(payload["ref"])
        if not row or row["user"] != actor_ref:
            return {"instruction": None}
        refunded = self.owner.billing_book.instruction_refunded(row["ref"])
        return {"instruction": {**deepcopy(row), "refunded_amount": refunded,
            "net_amount": round(row["amount"] - refunded, 2) if row["status"] == "posted" else 0.0}}

    def event(self, kind, payload):
        return Event(kind, deepcopy(payload), "system:payments", CATEGORY_SYSTEM)

    def finished(self, row, status, reason):
        return self.event(
            "PaymentInstructionFinished",
            {
                "ref": row["ref"],
                "status": status,
                "reason": reason,
                "at_sec": self.ctx.clock.seconds(),
                "provider_ref": row["provider_ref"],
                "app_id": row["app_id"],
                "user": row["user"],
            },
        )

    def funding_outcome(self, row):
        if self.ctx.clock.seconds() >= row["expires_at_sec"]:
            return "expired", "authorization_expired"
        account = self.owner.accounts[row["user"]]
        fund = self.funding_accounts[row["provider_ref"]]
        available = (
            round(
                account["bank_balance"]
                + account["credit_limit"]
                - account["credit_used"],
                2,
            )
            if row["direction"] == "resident_to_provider"
            else fund["balance"]
        )
        return (
            ("posted", "")
            if available >= row["amount"]
            else ("failed", "insufficient_funds")
        )

    def on_created(self, event):
        row = deepcopy(event.payload["instruction"])
        ref = row["ref"]
        if ref in self.instructions or ref in self.owner.settlements or ref in self.owner.billing_book.transfers:
            raise ValueError("duplicate payment instruction")
        self.instructions[ref] = row
        if row["action_ref"]:
            if row["action_ref"] in self.by_action:
                raise ValueError("async action already has a payment instruction")
            self.by_action[row["action_ref"]] = ref

    def on_resolved(self, event):
        ref = self.by_action.get(event.payload["ref"])
        row = self.instructions.get(ref)
        if not row or row["status"] != "waiting":
            return
        if (
            row["app_id"] != event.payload["app_id"]
            or row["user"] != event.payload["user"]
        ):
            raise ValueError("async completion identity differs from instruction")
        if event.payload["result"].get("status") not in row["accepted_statuses"]:
            status, reason = "voided", "decision_not_accepted"
        else:
            status, reason = self.funding_outcome(row)
        self.owner._publish(self.finished(row, status, reason))

    def on_action_changed(self, event):
        action = event.payload["action"]
        if action["status"] != "cancelled":
            return
        row = self.instructions.get(self.by_action.get(action["ref"]))
        if row and row["status"] == "waiting":
            self.owner._publish(self.finished(row, "cancelled", "action_cancelled"))

    def on_finished(self, event):
        p = event.payload
        row = self.instructions[p["ref"]]
        if any(p[field] != row[field] for field in ("provider_ref", "app_id", "user")):
            raise ValueError("payment completion routing differs from its fixed principals")
        if row["status"] != "waiting" or p["status"] not in TERMINAL:
            raise ValueError("payment instruction finished more than once")
        row.update(status=p["status"], reason=p["reason"], finished_at_sec=p["at_sec"])
        if p["status"] != "posted":
            return
        user, amount = row["user"], row["amount"]
        account = self.owner.accounts[user]
        fund = self.funding_accounts[row["provider_ref"]]
        if row["direction"] == "resident_to_provider":
            before_bank, before_credit = account["bank_balance"], account["credit_used"]
            if self.owner._debit(account, amount) is None:
                raise ValueError("posted instruction has insufficient funds")
            fund["balance"] = round(fund["balance"] + amount, 2)
            signed, method = -amount, "instruction_debit"
            bank = round(before_bank - account["bank_balance"], 2)
            credit = round(account["credit_used"] - before_credit, 2)
        else:
            if fund["balance"] < amount:
                raise ValueError("posted instruction exceeds provider funding")
            fund["balance"] = round(fund["balance"] - amount, 2)
            account["bank_balance"] = round(account["bank_balance"] + amount, 2)
            signed, method, bank, credit = amount, "instruction_credit", amount, 0
        self.owner._record(
            user,
            signed,
            fund["name"],
            method,
            row["ref"],
            bank_amount=bank,
            credit_amount=credit,
        )
        self.owner.settlements[row["ref"]]["remaining_refundable"] = 0
        self.owner._publish(
            self.event(
                "PaymentCompleted",
                {
                    "user": user,
                    "amount": amount,
                    "merchant": fund["name"],
                    "method": method,
                    "balance_after": account["bank_balance"],
                    "ref": row["ref"],
                },
            )
        )

    def snapshot(self):
        return deepcopy(
            {
                "funding_accounts": self.funding_accounts,
                "instructions": self.instructions,
            }
        )

    def restore(self, state):
        if type(state) is not dict or set(state) != {
            "funding_accounts",
            "instructions",
        }:
            raise ValueError("current payment instruction snapshot is required")
        funds, rows = (
            deepcopy(state["funding_accounts"]),
            deepcopy(state["instructions"]),
        )
        if type(funds) is not dict or type(rows) is not dict:
            raise ValueError("payment instruction snapshot collections must be objects")
        by_action = {}
        for ref, fund in funds.items():
            validate_value(fund, FUNDING_SCHEMA, path="payment_funding_account")
            if ref != fund["organization_ref"]:
                raise ValueError("funding account identity mismatch")
        for ref, row in rows.items():
            validate_value(row, INSTRUCTION_SCHEMA, path="payment_instruction")
            if (
                ref != row["ref"]
                or row["provider_ref"] not in funds
                or row["amount"] <= 0
            ):
                raise ValueError("invalid payment instruction identity or funding")
            if (row["status"] == "waiting") != (row["finished_at_sec"] is None):
                raise ValueError("payment instruction terminal time mismatch")
            if row["action_ref"]:
                if row["action_ref"] in by_action:
                    raise ValueError("duplicate payment instruction action binding")
                by_action[row["action_ref"]] = ref
        self.funding_accounts, self.instructions, self.by_action = (
            funds,
            rows,
            by_action,
        )

    def check_invariants(self):
        for row in self.funding_accounts.values():
            self.owner._money(row["balance"])
        for ref, row in self.instructions.items():
            if (row["status"] == "posted") != (ref in self.owner.settlements):
                raise ValueError("instruction outcome and settlement disagree")
