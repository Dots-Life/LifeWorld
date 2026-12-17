"""Time-bounded use/access rights, separate from title and from reservations."""

from copy import deepcopy

from ..core.events import Event, CATEGORY_SYSTEM
from ..kernel import CommandPlan, CommandRejected


class AssetRightsMixin:
    def register_rights(self):
        self.rights = {}
        registry = self.ctx.kernel.registry
        for name, handler in (
            ("asset.right.grant", self._grant_right),
            ("asset.right.handover", self._handover_right),
            ("asset.right.revoke", self._revoke_right),
        ):
            registry.register_command(name, handler)
        registry.register_query("asset.access.check", self._check_access)
        registry.register_query("asset.right.read", self._read_right)
        for name, handler in (
            ("AssetRightGranted", self._on_right_granted),
            ("AssetRightHandedOver", self._on_right_handover),
            ("AssetRightRevoked", self._on_right_revoked),
        ):
            self.ctx.bus.subscribe(name, handler, subscriber_name=self.name, priority=5)
        registry.register_commit_validator(
            "asset_right_conflicts", self._validate_rights
        )

    @staticmethod
    def _validate_right_command(command):
        from ..authoring.contracts import capability

        try:
            capability(command.kind, kind="command").validate_input(command.payload)
        except ValueError as exc:
            raise CommandRejected("invalid_asset_right", str(exc)) from exc

    def _grant_right(self, command):
        self._validate_right_command(command)
        p = command.payload
        asset = self.assets.get(p["asset_id"])
        if not asset or asset["owner_ref"] != command.actor_ref:
            raise CommandRejected(
                "asset_forbidden", "only the asset owner can grant rights"
            )
        if p["grant_id"] in self.rights:
            raise CommandRejected(
                "asset_right_conflict", "right identity already exists"
            )
        if p["end_sec"] <= max(p["start_sec"], self.ctx.clock.seconds()):
            raise CommandRejected(
                "invalid_asset_right", "a future nonempty right interval is required"
            )
        if len(p["rights"]) != len(set(p["rights"])) or not p["rights"]:
            raise CommandRejected(
                "invalid_asset_right", "rights must be nonempty and unique"
            )
        record = {**deepcopy(p), "owner_ref": command.actor_ref}
        self._validate_rights(candidate={**record, "revoked": False})
        return CommandPlan(
            {"grant_id": p["grant_id"], "status": "granted"},
            (Event("AssetRightGranted", record, command.source, CATEGORY_SYSTEM),),
            changed_refs=("asset:" + p["asset_id"], "asset-right:" + p["grant_id"]),
        )

    def _right_for(self, command):
        self._validate_right_command(command)
        row = self.rights.get(command.payload["grant_id"])
        if not row or command.actor_ref not in {row["owner_ref"], row["grantee_ref"]}:
            raise CommandRejected(
                "asset_right_forbidden", "right is unavailable to this principal"
            )
        return row

    @staticmethod
    def _right_identity(row):
        return {
            key: row[key]
            for key in ("grant_id", "asset_id", "owner_ref", "grantee_ref")
        }

    def _handover_right(self, command):
        row = self._right_for(command)
        now = self.ctx.clock.seconds()
        if (
            command.actor_ref != row["owner_ref"]
            or row["revoked"]
            or not row["start_sec"] <= now < row["end_sec"]
        ):
            raise CommandRejected(
                "asset_handover_forbidden", "owner and active right interval required"
            )
        if row["handed_over_at_sec"] is not None:
            return CommandPlan({"grant_id": row["grant_id"], "status": "handed_over"})
        return CommandPlan(
            {"grant_id": row["grant_id"], "status": "handed_over"},
            (
                Event(
                    "AssetRightHandedOver",
                    {**self._right_identity(row), "at_sec": now},
                    command.source,
                    CATEGORY_SYSTEM,
                ),
            ),
            changed_refs=("asset-right:" + row["grant_id"],),
        )

    def _revoke_right(self, command):
        row = self._right_for(command)
        now = self.ctx.clock.seconds()
        if row["revoked"]:
            return CommandPlan({"grant_id": row["grant_id"], "status": "revoked"})
        if (
            command.actor_ref != row["grantee_ref"]
            and not row["revocable"]
            and now < row["end_sec"]
        ):
            raise CommandRejected(
                "asset_right_irrevocable", "holder must release a nonrevocable grant"
            )
        return CommandPlan(
            {"grant_id": row["grant_id"], "status": "revoked"},
            (
                Event(
                    "AssetRightRevoked",
                    {
                        **self._right_identity(row),
                        "reason": command.payload["reason"],
                        "at_sec": now,
                    },
                    command.source,
                    CATEGORY_SYSTEM,
                ),
            ),
            changed_refs=(
                "asset:" + row["asset_id"],
                "asset-right:" + row["grant_id"],
            ),
        )

    def access(self, asset_id, principal, right, *, at_sec=None):
        if right not in {"use", "access", "alter"} or not principal:
            return False
        asset = self.assets.get(asset_id)
        if not asset:
            return False
        now = self.ctx.clock.seconds() if at_sec is None else at_sec
        active = [
            row
            for row in self.rights.values()
            if row["asset_id"] == asset_id
            and not row["revoked"]
            and row["start_sec"] <= now < row["end_sec"]
        ]
        if principal == asset["owner_ref"]:
            return not any(
                row["exclusive"]
                and row["grantee_ref"] != principal
                and right in row["rights"]
                for row in active
            )
        return any(
            row["grantee_ref"] == principal
            and right in row["rights"]
            and row["handed_over_at_sec"] is not None
            and row["handed_over_at_sec"] <= now
            for row in active
        )

    def covers(
        self, asset_id, principal, right, start_sec, end_sec, *, handed_over=False
    ):
        asset = self.assets.get(asset_id)
        if not asset or right not in {"use", "access", "alter"} or end_sec <= start_sec:
            return False
        rows = [
            row
            for row in self.rights.values()
            if row["asset_id"] == asset_id
            and not row["revoked"]
            and right in row["rights"]
            and row["start_sec"] < end_sec
            and start_sec < row["end_sec"]
        ]
        if principal == asset["owner_ref"]:
            return not any(
                row["exclusive"] and row["grantee_ref"] != principal for row in rows
            )
        intervals = sorted(
            (max(start_sec, row["start_sec"]), min(end_sec, row["end_sec"]))
            for row in rows
            if row["grantee_ref"] == principal
            and (
                not handed_over
                or row["handed_over_at_sec"] is not None
                and row["handed_over_at_sec"] <= start_sec
            )
        )
        covered = start_sec
        for left, right_edge in intervals:
            if left > covered:
                break
            covered = max(covered, right_edge)
        return covered >= end_sec

    def _check_access(self, payload, actor_ref, resource_ref, constraints):
        del resource_ref, constraints
        return {
            "allowed": self.access(payload["asset_id"], actor_ref, payload["right"])
        }

    def _read_right(self, payload, actor_ref, resource_ref, constraints):
        del resource_ref, constraints
        row = self.rights.get(payload["grant_id"])
        return {
            "right": deepcopy(row)
            if row and actor_ref in {row["owner_ref"], row["grantee_ref"]}
            else None
        }

    def _on_right_granted(self, event):
        self.rights[event.payload["grant_id"]] = {
            **deepcopy(event.payload),
            "revoked": False,
            "handed_over_at_sec": None,
            "history": [],
        }

    def _on_right_handover(self, event):
        row = self.rights[event.payload["grant_id"]]
        if self._right_identity(row) != {
            key: event.payload[key] for key in self._right_identity(row)
        }:
            raise ValueError("asset handover routing differs from its right")
        row["handed_over_at_sec"] = event.payload["at_sec"]
        row["history"].append(dict(action="handover", at_sec=event.payload["at_sec"]))

    def _on_right_revoked(self, event):
        row = self.rights[event.payload["grant_id"]]
        if self._right_identity(row) != {
            key: event.payload[key] for key in self._right_identity(row)
        }:
            raise ValueError("asset revocation routing differs from its right")
        row["revoked"] = True
        row["history"].append(dict(action="revoke", **deepcopy(event.payload)))

    def _validate_rights(self, candidate=None):
        rows = [row for row in self.rights.values() if not row["revoked"]]
        if candidate is not None:
            rows.append(candidate)
        for index, row in enumerate(rows):
            for other in rows[index + 1 :]:
                if (
                    row["asset_id"] == other["asset_id"]
                    and (row["exclusive"] or other["exclusive"])
                    and set(row["rights"]) & set(other["rights"])
                    and row["start_sec"] < other["end_sec"]
                    and other["start_sec"] < row["end_sec"]
                ):
                    raise CommandRejected(
                        "asset_right_conflict", "exclusive asset rights overlap"
                    )
