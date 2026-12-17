"""Delegation, consent, and scoped authority."""

from __future__ import annotations
from copy import deepcopy
from datetime import datetime
from typing import Any
from ..core.base_system import BaseSystem
from ..core.events import CATEGORY_SYSTEM, Event
from ..kernel import CommandPlan, CommandRejected


class AuthoritySystem(BaseSystem):
    name = "authority"

    def __init__(self, ctx):
        super().__init__(ctx)
        self.grants: dict[str, dict[str, Any]] = {}

    def register(self):
        self.ctx.bus.subscribe(
            "AuthorityGranted", self._on_granted, subscriber_name=self.name, priority=4
        )
        self.ctx.bus.subscribe(
            "AuthorityRevoked", self._on_revoked, subscriber_name=self.name, priority=4
        )
        r = self.ctx.kernel.registry
        r.register_command("authority.grant", self._plan_grant)
        r.register_command("authority.revoke", self._plan_revoke)
        r.register_query("authority.permission.check", self._query_check)
        r.register_query("authority.grants.list", self._query_list)

    def _expiry(self, expires_at: str) -> datetime | None:
        return (
            self.ctx.clock.parse_datetime(expires_at, label="authority.expires_at")
            if expires_at
            else None
        )

    def grant(
        self,
        grant_id,
        principal_ref,
        delegate_ref,
        permission,
        resource_ref="*",
        expires_at="",
        constraints=None,
    ):
        expires_at = str(expires_at).strip()
        self._expiry(expires_at)
        self.grants[grant_id] = {
            "grant_id": grant_id,
            "principal_ref": principal_ref,
            "delegate_ref": delegate_ref,
            "permission": permission,
            "resource_ref": resource_ref or "*",
            "expires_at": expires_at,
            "constraints": deepcopy(constraints or {}),
            "revoked": False,
        }

    def allows(self, delegate_ref, permission, resource_ref="", *, principal_ref="", context=None):
        now = self.ctx.clock.now()
        for value in self.grants.values():
            if (
                value["revoked"]
                or (principal_ref and value["principal_ref"] != principal_ref)
                or value["delegate_ref"] != delegate_ref
                or value["permission"] != permission
            ):
                continue
            if value["resource_ref"] not in {"*", resource_ref}:
                continue
            expiry = self._expiry(value["expires_at"])
            if expiry is not None and now >= expiry:
                continue
            if any((context or {}).get(key) != expected
                   for key, expected in value["constraints"].items()):
                continue
            return True
        return False

    def _plan_grant(self, command):
        p = command.payload
        required = ("grant_id", "principal_ref", "delegate_ref", "permission")
        if any(not str(p.get(k, "")).strip() for k in required):
            raise CommandRejected("invalid_authority", "grant identity is required")
        if command.actor_ref != p["principal_ref"]:
            raise CommandRejected("authority_forbidden", "only the principal may delegate")
        if p["grant_id"] in self.grants:
            raise CommandRejected("authority_id_conflict", "grant identity already exists")
        try:
            self._expiry(str(p.get("expires_at", "")).strip())
        except ValueError as exc:
            raise CommandRejected("invalid_authority", str(exc)) from exc
        return CommandPlan(
            {"grant_id": p["grant_id"]},
            (Event("AuthorityGranted", dict(p), command.source, CATEGORY_SYSTEM),),
            changed_refs=(f"authority:{p['grant_id']}",),
        )

    def _plan_revoke(self, command):
        gid = str(command.payload.get("grant_id", ""))
        if gid not in self.grants:
            raise CommandRejected("authority_not_found", "authority grant not found")
        if command.actor_ref != self.grants[gid]["principal_ref"]:
            raise CommandRejected("authority_forbidden", "only the principal may revoke")
        return CommandPlan(
            {"grant_id": gid, "status": "revoked"},
            (
                Event(
                    "AuthorityRevoked",
                    {"grant_id": gid},
                    command.source,
                    CATEGORY_SYSTEM,
                ),
            ),
            changed_refs=(f"authority:{gid}",),
        )

    def _on_granted(self, event):
        p = event.payload
        self.grant(
            p["grant_id"],
            p["principal_ref"],
            p["delegate_ref"],
            p["permission"],
            p.get("resource_ref", "*"),
            p.get("expires_at", ""),
            p.get("constraints"),
        )

    def _on_revoked(self, event):
        self.grants[event.payload["grant_id"]]["revoked"] = True

    def _query_check(self, payload, actor_ref, resource_ref, constraints):
        del constraints
        permission = str(payload.get("permission", ""))
        target = str(payload.get("resource_ref") or resource_ref)
        return {
            "allowed": self.allows(actor_ref, permission, target),
            "permission": permission,
            "resource_ref": target,
        }

    def _query_list(self, payload, actor_ref, resource_ref, constraints):
        del resource_ref, constraints
        delegate = str(payload.get("delegate_ref") or actor_ref)
        return {
            "grants": [
                deepcopy(v)
                for v in self.grants.values()
                if v["delegate_ref"] == delegate and not v["revoked"]
            ]
        }

    def snapshot(self):
        return {"grants": self.grants}

    def restore(self, state):
        self.grants = deepcopy(state.get("grants", {}))
