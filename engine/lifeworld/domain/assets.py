"""Owned physical assets and their changing condition."""

from __future__ import annotations
from copy import deepcopy
from typing import Any
from ..core.base_system import BaseSystem
from .interruptions import OperationalInterruptionMixin
from ..core.events import CATEGORY_SYSTEM, Event
from ..kernel import CommandPlan, CommandRejected
from .asset_rights import AssetRightsMixin


class AssetSystem(OperationalInterruptionMixin, AssetRightsMixin, BaseSystem):
    name = "assets"

    def __init__(self, ctx):
        super().__init__(ctx)
        self.assets: dict[str, dict[str, Any]] = {}

    def register(self):
        self.register_interruptions()
        self.register_rights()
        self.ctx.bus.subscribe(
            "AssetRegistered",
            self._on_registered,
            subscriber_name=self.name,
            priority=5,
        )
        self.ctx.bus.subscribe(
            "AssetConditionChanged",
            self._on_condition,
            subscriber_name=self.name,
            priority=5,
        )
        r = self.ctx.kernel.registry
        r.register_command("asset.register", self._plan_register)
        r.register_command("asset.condition.update", self._plan_condition)
        r.register_query("asset.read", self._query_read)
        r.register_query("asset.list", self._query_list)

    def add(
        self,
        asset_id,
        owner_ref,
        kind,
        name,
        place_id="",
        condition="good",
        attributes=None,
    ):
        self.assets[asset_id] = {
            "asset_id": asset_id,
            "owner_ref": owner_ref,
            "kind": kind,
            "name": name,
            "place_id": place_id,
            "condition": condition,
            "attributes": deepcopy(attributes or {}),
            "history": [],
        }

    def get(self, asset_id):
        return deepcopy(self.assets.get(asset_id))

    def _plan_register(self, command):
        p = command.payload
        if (
            not str(p.get("asset_id", "")).strip()
            or not str(p.get("kind", "")).strip()
            or not str(p.get("name", "")).strip()
        ):
            raise CommandRejected("invalid_asset", "asset identity required")
        if (
            p["asset_id"] in self.assets
            or not command.actor_ref
            or p.get("owner_ref", command.actor_ref) != command.actor_ref
        ):
            raise CommandRejected(
                "invalid_asset", "a new asset must be registered by its owner"
            )
        value = {**dict(p), "owner_ref": command.actor_ref}
        return CommandPlan(
            {"asset_id": p["asset_id"]},
            (Event("AssetRegistered", value, command.source, CATEGORY_SYSTEM),),
            changed_refs=(f"asset:{p['asset_id']}",),
        )

    def _plan_condition(self, command):
        aid = str(command.payload.get("asset_id", ""))
        asset = self.assets.get(aid)
        if not asset or asset["owner_ref"] != command.actor_ref:
            raise CommandRejected("asset_not_found", "asset unavailable")
        condition = str(command.payload.get("condition", "")).strip()
        if not condition:
            raise CommandRejected("invalid_condition", "condition required")
        return CommandPlan(
            {"asset_id": aid, "condition": condition},
            (
                Event(
                    "AssetConditionChanged",
                    {
                        "asset_id": aid,
                        "condition": condition,
                        "detail": str(command.payload.get("detail", "")),
                    },
                    command.source,
                    CATEGORY_SYSTEM,
                ),
            ),
            changed_refs=(f"asset:{aid}",),
        )

    def _on_registered(self, event):
        p = event.payload
        self.add(
            p["asset_id"],
            p["owner_ref"],
            p["kind"],
            p["name"],
            p.get("place_id", ""),
            p.get("condition", "good"),
            p.get("attributes"),
        )

    def _on_condition(self, event):
        a = self.assets[event.payload["asset_id"]]
        a["condition"] = event.payload["condition"]
        a["history"].append(
            {
                "condition": a["condition"],
                "detail": event.payload.get("detail", ""),
                "at": self.ctx.clock.iso(),
            }
        )

    def _view_for(self, asset, principal):
        if asset["owner_ref"] == principal:
            return deepcopy(asset)
        if any(
            row["asset_id"] == asset["asset_id"]
            and row["grantee_ref"] == principal
            and not row["revoked"]
            and row["end_sec"] > self.ctx.clock.seconds()
            for row in self.rights.values()
        ):
            # A signed future grant identifies the premises before handover;
            # the owner's private annotations/history are not disclosed.
            return {
                **{
                    key: deepcopy(value)
                    for key, value in asset.items()
                    if key not in {"attributes", "history"}
                },
                "attributes": {},
                "history": [],
            }
        return None

    def _query_read(self, payload, actor_ref, resource_ref, constraints):
        del resource_ref, constraints
        asset = self.assets.get(str(payload.get("asset_id", "")))
        return {"asset": self._view_for(asset, actor_ref) if asset else None}

    def _query_list(self, payload, actor_ref, resource_ref, constraints):
        del resource_ref, constraints
        kind = str(payload.get("kind", ""))
        return {
            "assets": [
                view
                for asset in self.assets.values()
                if (not kind or asset["kind"] == kind)
                and (view := self._view_for(asset, actor_ref)) is not None
            ]
        }

    def snapshot(self):
        return {
            "assets": self.assets,
            "rights": self.rights,
            "interruptions": self.interruptions,
        }

    def restore(self, state):
        if set(state) != {"assets", "rights", "interruptions"}:
            raise ValueError("current assets snapshot required")
        self.interruptions = deepcopy(state["interruptions"])
        self.assets = deepcopy(state["assets"])
        self.rights = deepcopy(state["rights"])
