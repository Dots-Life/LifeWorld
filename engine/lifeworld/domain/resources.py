"""Typed scarce-resource ledger with holds, conservation, and invariants."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import replace
from typing import Any

from ..core.base_system import BaseSystem
from .resource_windows import ResourceWindowMixin
from ..core.events import CATEGORY_SYSTEM, Event
from ..kernel import CommandPlan, CommandRejected

_RESOURCE_KINDS = {"capacity", "flow", "budget", "right"}


class ResourceSystem(ResourceWindowMixin, BaseSystem):
    name = "resources"

    def __init__(self, ctx):
        super().__init__(ctx)
        self.definitions: dict[str, dict[str, Any]] = {}
        self.accounts: dict[str, dict[str, Any]] = {}
        self.holds: dict[str, dict[str, Any]] = {}
        self.ledger: list[dict[str, Any]] = []

    def register(self) -> None:
        self.register_windows()
        for event_type, handler in (
            ("ResourceDefined", self._on_defined),
            ("ResourceAccountOpened", self._on_account_opened),
            ("ResourceIssued", self._on_issued),
            ("ResourceRetired", self._on_retired),
            ("ResourceTransferred", self._on_transferred),
            ("ResourceHeld", self._on_held),
            ("ResourceHoldReleased", self._on_hold_released),
            ("ResourceHoldConsumed", self._on_hold_consumed),
        ):
            self.ctx.bus.subscribe(
                event_type, handler, subscriber_name=self.name, priority=4
            )
        registry = self.ctx.kernel.registry
        registry.register_command("resource.define", self._plan_define)
        registry.register_command("resource.account.open", self._plan_open)
        registry.register_command("resource.issue", self._plan_issue)
        registry.register_command("resource.retire", self._plan_retire)
        registry.register_command("resource.transfer", self._plan_transfer)
        registry.register_command("resource.hold", self._plan_hold)
        registry.register_command("resource.release", self._plan_release)
        registry.register_command("resource.consume", self._plan_consume)
        registry.register_query("resource.account.read", self._query_account)
        registry.register_query("resource.availability.read", self._query_availability)
        registry.register_query("resource.ledger.read", self._query_ledger)
        registry.register_invariant("resource_conservation", self._check_invariants)

    @staticmethod
    def account_ref(resource_id: str, holder_ref: str) -> str:
        return f"{resource_id}|{holder_ref}"

    def define(
        self,
        resource_id: str,
        owner_ref: str,
        kind: str,
        unit: str,
        *,
        allow_negative: bool = False,
        attributes: dict[str, Any] | None = None,
    ) -> None:
        if kind not in _RESOURCE_KINDS:
            raise ValueError(f"unknown resource kind: {kind}")
        self.definitions[resource_id] = {
            "resource_id": resource_id,
            "owner_ref": owner_ref,
            "kind": kind,
            "unit": unit,
            "allow_negative": bool(allow_negative),
            "attributes": deepcopy(attributes or {}),
            "active": True,
        }

    def open_account(self, resource_id: str, holder_ref: str, balance: int = 0) -> None:
        if resource_id not in self.definitions:
            raise KeyError(resource_id)
        key = self.account_ref(resource_id, holder_ref)
        self.accounts[key] = {
            "account_ref": key,
            "resource_id": resource_id,
            "holder_ref": holder_ref,
            "balance": int(balance),
            "held": 0,
        }

    def available(self, resource_id: str, holder_ref: str) -> int:
        account = self.accounts.get(self.account_ref(resource_id, holder_ref))
        if account is None:
            return 0
        if self.definitions[resource_id]["kind"] == "capacity":
            return self.guaranteed_available(resource_id, holder_ref)
        return int(account["balance"] - account["held"])

    def hold_record(self, hold_id):
        return deepcopy(self.holds.get(hold_id))

    def person_time_plan(self, command, subject_ref, hold_id, start_sec, end_sec):
        """Actual exclusive participation lasts until its owner reports the end.

        Expected completion is not an automatic release: a delayed trip must
        still prevent the same resident from starting another physical activity.
        Future appointment promises remain separate finite windows.
        """
        if type(start_sec) is not int or type(end_sec) is not int or start_sec != self.ctx.clock.seconds() or end_sec <= start_sec:
            raise CommandRejected("invalid_resource_window", "an actual activity must start now with a later expected end")
        resource_id = "person-time:" + subject_ref
        creation = self.capacity_pool_events(resource_id, subject_ref, 1, command.source)
        if hold_id in self.holds:
            raise CommandRejected("resource_window_conflict", "actual participation identity is already used")
        if not creation and self.available(resource_id, subject_ref) < 1:
            raise CommandRejected("resource_insufficient", "the person is already participating in another activity")
        return CommandPlan(events=(*creation, Event("ResourceHeld", dict(hold_id=hold_id,
            resource_id=resource_id, holder_ref=subject_ref, amount=1,
            beneficiary_ref=subject_ref, expires_at_sec=None), command.source, CATEGORY_SYSTEM)),
            changed_refs=("resource-hold:" + hold_id, "resource-account:" + self.account_ref(resource_id, subject_ref)))

    def release_person_time_plan(self, command, hold_id):
        return self._plan_release(replace(command, payload={"hold_id": hold_id}))

    def _authorized_holder(self, command, holder_ref: str) -> bool:
        return (
            command.actor_ref == holder_ref
            or command.source.startswith("system:")
            or bool(command.authorization.get("act_for_holder"))
        )

    def _amount(self, command) -> int:
        amount = int(command.payload.get("amount", command.payload.get("quantity", 0)))
        max_amount = command.authorization.get("max_amount")
        if amount <= 0:
            raise CommandRejected(
                "invalid_resource_amount", "resource amount must be positive"
            )
        if max_amount is not None and amount > int(max_amount):
            raise CommandRejected(
                "resource_limit_exceeded", "resource amount exceeds grant"
            )
        return amount

    def _account(self, resource_id: str, holder_ref: str) -> dict[str, Any]:
        account = self.accounts.get(self.account_ref(resource_id, holder_ref))
        if account is None:
            raise CommandRejected(
                "resource_account_not_found", "resource account unavailable"
            )
        return account

    def _plan_define(self, command):
        payload = command.payload
        resource_id = str(payload.get("resource_id", "")).strip()
        owner_ref = str(payload.get("owner_ref", command.actor_ref)).strip()
        kind = str(payload.get("kind", "")).strip()
        unit = str(payload.get("unit", "unit")).strip()
        if not resource_id or not owner_ref or kind not in _RESOURCE_KINDS:
            raise CommandRejected(
                "invalid_resource", "valid resource identity and kind required"
            )
        if not command.source.startswith("system:") and not command.authorization.get(
            "define"
        ):
            raise CommandRejected(
                "resource_forbidden", "resource definition requires authority"
            )
        value = {
            "resource_id": resource_id,
            "owner_ref": owner_ref,
            "kind": kind,
            "unit": unit,
            "allow_negative": bool(payload.get("allow_negative", False)),
            "attributes": dict(payload.get("attributes") or {}),
        }
        return CommandPlan(
            {"resource_id": resource_id},
            (Event("ResourceDefined", value, command.source, CATEGORY_SYSTEM),),
            changed_refs=(f"resource:{resource_id}",),
        )

    def _plan_open(self, command):
        resource_id = str(command.payload.get("resource_id", ""))
        holder_ref = str(command.payload.get("holder_ref", command.actor_ref))
        if resource_id not in self.definitions or not holder_ref:
            raise CommandRejected(
                "invalid_resource_account", "known resource and holder required"
            )
        key = self.account_ref(resource_id, holder_ref)
        if key in self.accounts:
            return CommandPlan({"account": deepcopy(self.accounts[key])})
        initial = int(command.payload.get("initial_balance", 0))
        if initial and not command.source.startswith("system:"):
            raise CommandRejected(
                "resource_forbidden", "only an institution may issue initial stock"
            )
        return CommandPlan(
            {"account_ref": key},
            (
                Event(
                    "ResourceAccountOpened",
                    {
                        "resource_id": resource_id,
                        "holder_ref": holder_ref,
                        "balance": initial,
                    },
                    command.source,
                    CATEGORY_SYSTEM,
                ),
            ),
            changed_refs=(f"resource-account:{key}",),
        )

    def _plan_issue(self, command):
        resource_id = str(command.payload.get("resource_id", ""))
        holder_ref = str(command.payload.get("holder_ref", ""))
        amount = self._amount(command)
        definition = self.definitions.get(resource_id)
        if not definition or not holder_ref:
            raise CommandRejected(
                "resource_not_found", "known resource and holder required"
            )
        if not command.source.startswith("system:") and not command.authorization.get(
            "issue"
        ):
            raise CommandRejected(
                "resource_forbidden", "resource issuance requires authority"
            )
        self._account(resource_id, holder_ref)
        return self._mutation_plan(
            "ResourceIssued", resource_id, holder_ref, amount, command
        )

    def _plan_retire(self, command):
        resource_id = str(command.payload.get("resource_id", ""))
        holder_ref = str(command.payload.get("holder_ref", command.actor_ref))
        amount = self._amount(command)
        if not self._authorized_holder(command, holder_ref):
            raise CommandRejected(
                "resource_forbidden", "actor cannot retire this resource"
            )
        if self.available(resource_id, holder_ref) < amount:
            raise CommandRejected(
                "resource_insufficient", "insufficient available resource"
            )
        return self._mutation_plan(
            "ResourceRetired", resource_id, holder_ref, amount, command
        )

    def _plan_transfer(self, command):
        resource_id = str(command.payload.get("resource_id", ""))
        source_ref = str(command.payload.get("from_ref", command.actor_ref))
        destination_ref = str(command.payload.get("to_ref", ""))
        amount = self._amount(command)
        if not destination_ref or not self._authorized_holder(command, source_ref):
            raise CommandRejected(
                "resource_forbidden", "actor cannot transfer this resource"
            )
        if self.available(resource_id, source_ref) < amount:
            raise CommandRejected(
                "resource_insufficient", "insufficient available resource"
            )
        self._account(resource_id, destination_ref)
        return CommandPlan(
            {"status": "transferred", "amount": amount},
            (
                Event(
                    "ResourceTransferred",
                    {
                        "resource_id": resource_id,
                        "from_ref": source_ref,
                        "to_ref": destination_ref,
                        "amount": amount,
                        "reason": str(command.payload.get("reason", "transfer")),
                    },
                    command.source,
                    CATEGORY_SYSTEM,
                ),
            ),
            changed_refs=(
                f"resource-account:{self.account_ref(resource_id, source_ref)}",
                f"resource-account:{self.account_ref(resource_id, destination_ref)}",
            ),
        )

    def _plan_hold(self, command):
        resource_id = str(command.payload.get("resource_id", ""))
        holder_ref = str(command.payload.get("holder_ref", command.actor_ref))
        hold_id = str(command.payload.get("hold_id", "")).strip()
        amount = self._amount(command)
        if not hold_id or not self._authorized_holder(command, holder_ref):
            raise CommandRejected(
                "resource_forbidden", "valid hold and holder authority required"
            )
        if hold_id in self.holds:
            return CommandPlan({"hold": deepcopy(self.holds[hold_id])})
        if self.available(resource_id, holder_ref) < amount:
            raise CommandRejected(
                "resource_insufficient", "insufficient available resource"
            )
        return CommandPlan(
            {"hold_id": hold_id, "status": "held"},
            (
                Event(
                    "ResourceHeld",
                    {
                        "hold_id": hold_id,
                        "resource_id": resource_id,
                        "holder_ref": holder_ref,
                        "amount": amount,
                        "beneficiary_ref": str(
                            command.payload.get("beneficiary_ref", "")
                        ),
                        "expires_at_sec": command.payload.get("expires_at_sec"),
                    },
                    command.source,
                    CATEGORY_SYSTEM,
                ),
            ),
            changed_refs=(
                f"resource-hold:{hold_id}",
                f"resource-account:{self.account_ref(resource_id, holder_ref)}",
            ),
        )

    def _plan_release(self, command):
        hold_id = str(command.payload.get("hold_id", ""))
        hold = self.holds.get(hold_id)
        if not hold or hold["status"] != "held":
            raise CommandRejected("resource_hold_not_found", "active hold required")
        if not self._authorized_holder(command, hold["holder_ref"]):
            raise CommandRejected(
                "resource_forbidden", "actor cannot release this hold"
            )
        return CommandPlan(
            {"hold_id": hold_id, "status": "released"},
            (
                Event(
                    "ResourceHoldReleased",
                    {"hold_id": hold_id},
                    command.source,
                    CATEGORY_SYSTEM,
                ),
            ),
            changed_refs=(
                f"resource-hold:{hold_id}",
                f"resource-account:{self.account_ref(hold['resource_id'], hold['holder_ref'])}",
            ),
        )

    def _plan_consume(self, command):
        hold_id = str(command.payload.get("hold_id", ""))
        hold = self.holds.get(hold_id)
        if not hold or hold["status"] != "held":
            raise CommandRejected("resource_hold_not_found", "active hold required")
        if not self._authorized_holder(command, hold["holder_ref"]):
            raise CommandRejected(
                "resource_forbidden", "actor cannot consume this hold"
            )
        return CommandPlan(
            {"hold_id": hold_id, "status": "consumed", "amount": hold["amount"]},
            (
                Event(
                    "ResourceHoldConsumed",
                    {"hold_id": hold_id},
                    command.source,
                    CATEGORY_SYSTEM,
                ),
            ),
            changed_refs=(
                f"resource-hold:{hold_id}",
                f"resource-account:{self.account_ref(hold['resource_id'], hold['holder_ref'])}",
            ),
        )

    def _mutation_plan(self, event_type, resource_id, holder_ref, amount, command):
        key = self.account_ref(resource_id, holder_ref)
        return CommandPlan(
            {"account_ref": key, "amount": amount},
            (
                Event(
                    event_type,
                    {
                        "resource_id": resource_id,
                        "holder_ref": holder_ref,
                        "amount": amount,
                        "reason": str(command.payload.get("reason", event_type)),
                    },
                    command.source,
                    CATEGORY_SYSTEM,
                ),
            ),
            changed_refs=(f"resource-account:{key}",),
        )

    def _on_defined(self, event):
        self.define(**event.payload)

    def _on_account_opened(self, event):
        self.open_account(
            event.payload["resource_id"],
            event.payload["holder_ref"],
            int(event.payload.get("balance", 0)),
        )

    def _on_issued(self, event):
        self._post(event, int(event.payload["amount"]))

    def _on_retired(self, event):
        self._post(event, -int(event.payload["amount"]))

    def _on_transferred(self, event):
        payload = event.payload
        amount = int(payload["amount"])
        self.accounts[self.account_ref(payload["resource_id"], payload["from_ref"])][
            "balance"
        ] -= amount
        self.accounts[self.account_ref(payload["resource_id"], payload["to_ref"])][
            "balance"
        ] += amount
        self.ledger.append(
            {**deepcopy(payload), "event_id": event.event_id, "at_sec": event.at_sec}
        )

    def _on_held(self, event):
        payload = event.payload
        self.holds[payload["hold_id"]] = {
            **deepcopy(payload),
            "status": "held",
            "created_at_sec": event.at_sec,
        }
        self.accounts[self.account_ref(payload["resource_id"], payload["holder_ref"])][
            "held"
        ] += int(payload["amount"])

    def _on_hold_released(self, event):
        hold = self.holds[event.payload["hold_id"]]
        hold["status"] = "released"
        self.accounts[self.account_ref(hold["resource_id"], hold["holder_ref"])][
            "held"
        ] -= int(hold["amount"])

    def _on_hold_consumed(self, event):
        hold = self.holds[event.payload["hold_id"]]
        hold["status"] = "consumed"
        account = self.accounts[
            self.account_ref(hold["resource_id"], hold["holder_ref"])
        ]
        account["held"] -= int(hold["amount"])
        account["balance"] -= int(hold["amount"])
        self.ledger.append(
            {
                "kind": "hold_consumed",
                **deepcopy(hold),
                "event_id": event.event_id,
                "at_sec": event.at_sec,
            }
        )

    def _post(self, event, delta: int):
        payload = event.payload
        self.accounts[self.account_ref(payload["resource_id"], payload["holder_ref"])][
            "balance"
        ] += delta
        self.ledger.append(
            {
                "kind": event.type,
                **deepcopy(payload),
                "event_id": event.event_id,
                "at_sec": event.at_sec,
            }
        )

    def _query_account(self, payload, actor_ref, resource_ref, constraints):
        del resource_ref
        resource_id = str(payload.get("resource_id", ""))
        holder_ref = str(payload.get("holder_ref", actor_ref))
        if holder_ref != actor_ref and not constraints.get("read_other_holders"):
            return {"account": None}
        account = deepcopy(self.accounts.get(self.account_ref(resource_id, holder_ref)))
        if account:
            account["available"] = self.available(resource_id, holder_ref)
        return {"account": account}

    def _query_availability(self, payload, actor_ref, resource_ref, constraints):
        del resource_ref
        holder_ref = str(payload.get("holder_ref", actor_ref))
        if holder_ref != actor_ref and not constraints.get("read_other_holders"):
            return {"available": 0}
        resource_id = str(payload.get("resource_id", ""))
        return {
            "resource_id": resource_id,
            "holder_ref": holder_ref,
            "available": self.available(resource_id, holder_ref),
        }

    def _query_ledger(self, payload, actor_ref, resource_ref, constraints):
        del resource_ref
        holder_ref = str(payload.get("holder_ref", actor_ref))
        if holder_ref != actor_ref and not constraints.get("read_other_holders"):
            return {"entries": []}
        rows = [
            deepcopy(row)
            for row in self.ledger
            if holder_ref
            in {row.get("holder_ref"), row.get("from_ref"), row.get("to_ref")}
        ]
        return {"entries": rows[-int(payload.get("limit", 100)) :]}

    def _check_invariants(self) -> None:
        held_by_account: dict[str, int] = {}
        for hold in self.holds.values():
            if hold["status"] == "held":
                key = self.account_ref(hold["resource_id"], hold["holder_ref"])
                held_by_account[key] = held_by_account.get(key, 0) + int(hold["amount"])
        for key, account in self.accounts.items():
            if int(account["held"]) != held_by_account.get(key, 0):
                raise ValueError(f"hold total mismatch for {key}")
            definition = self.definitions[account["resource_id"]]
            if not definition["allow_negative"] and int(account["balance"]) < 0:
                raise ValueError(f"negative resource balance for {key}")
            if (
                definition["kind"] == "capacity"
                and self.guaranteed_available(
                    account["resource_id"], account["holder_ref"]
                )
                < 0
            ):
                raise ValueError(f"capacity windows exceed balance for {key}")
            if int(account["held"]) < 0 or int(account["held"]) > int(
                account["balance"]
            ):
                raise ValueError(f"invalid held balance for {key}")

    def snapshot(self):
        return {
            "definitions": deepcopy(self.definitions),
            "accounts": deepcopy(self.accounts),
            "holds": deepcopy(self.holds),
            "ledger": deepcopy(self.ledger),
            "windows": deepcopy(self.windows),
        }

    def restore(self, state):
        self.windows = deepcopy(state["windows"])
        self.definitions = deepcopy(state.get("definitions", {}))
        self.accounts = deepcopy(state.get("accounts", {}))
        self.holds = deepcopy(state.get("holds", {}))
        self.ledger = deepcopy(state.get("ledger", []))
