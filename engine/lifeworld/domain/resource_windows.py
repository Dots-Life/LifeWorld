"""Finite capacity promises on the scarce-resource owner's ledger."""

from copy import deepcopy
from ..core.events import Event, CATEGORY_SYSTEM
from ..kernel import CommandPlan, CommandRejected


class ResourceWindowMixin:
    def register_windows(self):
        self.windows = {}
        for name, handler in (
            ("ResourceWindowReserved", self._on_window),
            ("ResourceWindowReleased", self._on_window_released),
        ):
            self.ctx.bus.subscribe(name, handler, subscriber_name=self.name, priority=4)

    def capacity_pool_events(self, resource_id, owner_ref, capacity, source):
        if (
            type(capacity) is not int
            or capacity < 1
            or not resource_id
            or not owner_ref
        ):
            raise CommandRejected(
                "invalid_capacity_pool",
                "capacity pool needs owner, identity and positive integer capacity",
            )
        definition = self.definitions.get(resource_id)
        account = self.accounts.get(self.account_ref(resource_id, owner_ref))
        if definition:
            if (
                definition["kind"] != "capacity"
                or definition["owner_ref"] != owner_ref
                or not account
                or account["balance"] != capacity
            ):
                raise CommandRejected(
                    "capacity_pool_conflict",
                    "capacity binding differs from the ledger owner or capacity",
                )
            return ()
        return (
            Event(
                "ResourceDefined",
                dict(
                    resource_id=resource_id,
                    owner_ref=owner_ref,
                    kind="capacity",
                    unit="slot",
                    allow_negative=False,
                    attributes={},
                ),
                source,
                CATEGORY_SYSTEM,
            ),
            Event(
                "ResourceAccountOpened",
                dict(resource_id=resource_id, holder_ref=owner_ref, balance=capacity),
                source,
                CATEGORY_SYSTEM,
            ),
        )

    def bootstrap_capacity_pool(self, resource_id, owner_ref, capacity):
        events = self.capacity_pool_events(
            resource_id, owner_ref, capacity, "system:resources"
        )
        if events:
            self.define(resource_id, owner_ref, "capacity", "slot")
            self.open_account(resource_id, owner_ref, capacity)

    def window(self, window_id):
        return deepcopy(self.windows.get(window_id))

    def unbounded_held(self, resource_id, holder_ref):
        account = self.accounts.get(self.account_ref(resource_id, holder_ref))
        return int(account["held"]) if account else 0

    def next_window_end(self, resource_id, holder_ref):
        now = self.ctx.clock.seconds()
        ends = [
            row["end_sec"]
            for row in self.windows.values()
            if row["resource_id"] == resource_id
            and row["holder_ref"] == holder_ref
            and row["status"] == "reserved"
            and row["end_sec"] > now
        ]
        return min(ends) if ends else None

    def window_changes(
        self, resource_id, holder_ref, start_sec, end_sec, *, exclude_window_id=""
    ):
        changes = {start_sec: 0, end_sec: 0}
        for row in self.windows.values():
            if (
                row["resource_id"] != resource_id
                or row["holder_ref"] != holder_ref
                or row["status"] != "reserved"
                or row["window_id"] == exclude_window_id
            ):
                continue
            left, right = max(start_sec, row["start_sec"]), min(end_sec, row["end_sec"])
            if left < right:
                changes[left] = changes.get(left, 0) + row["amount"]
                changes[right] = changes.get(right, 0) - row["amount"]
        return changes

    def available_during(
        self, resource_id, holder_ref, start_sec, end_sec, *, exclude_window_id=""
    ):
        account = self.accounts.get(self.account_ref(resource_id, holder_ref))
        if not account or end_sec <= start_sec:
            return 0
        active, peak = 0, 0
        for at, delta in sorted(
            self.window_changes(
                resource_id,
                holder_ref,
                start_sec,
                end_sec,
                exclude_window_id=exclude_window_id,
            ).items()
        ):
            active += delta
            if at < end_sec:
                peak = max(peak, active)
        return int(account["balance"] - account["held"] - peak)

    def guaranteed_available(self, resource_id, holder_ref):
        # An unbounded hold must honor all already-promised future windows.
        now = self.ctx.clock.seconds()
        last = max(
            (
                row["end_sec"]
                for row in self.windows.values()
                if row["resource_id"] == resource_id
                and row["holder_ref"] == holder_ref
                and row["status"] == "reserved"
            ),
            default=now + 1,
        )
        return self.available_during(resource_id, holder_ref, now, max(last, now + 1))

    def window_plan(
        self,
        command,
        *,
        window_id,
        resource_id,
        holder_ref,
        amount,
        start_sec,
        end_sec,
        replace_existing=False,
    ):
        definition = self.definitions.get(resource_id)
        previous = self.windows.get(window_id)
        if (
            not definition
            or definition["kind"] != "capacity"
            or not window_id
            or type(amount) is not int
            or amount <= 0
            or type(start_sec) is not int
            or type(end_sec) is not int
            or start_sec < self.ctx.clock.seconds()
            or end_sec <= start_sec
        ):
            raise CommandRejected(
                "invalid_resource_window",
                "finite capacity interval and positive quantity required",
            )
        if previous and (
            not replace_existing
            or previous["status"] != "reserved"
            or previous["resource_id"] != resource_id
            or previous["holder_ref"] != holder_ref
        ):
            raise CommandRejected(
                "resource_window_conflict",
                "window identity cannot be reused or rebound",
            )
        if (
            self.available_during(
                resource_id,
                holder_ref,
                start_sec,
                end_sec,
                exclude_window_id=window_id if replace_existing else "",
            )
            < amount
        ):
            raise CommandRejected(
                "resource_insufficient", "capacity already promised in this interval"
            )
        value = dict(
            window_id=window_id,
            resource_id=resource_id,
            holder_ref=holder_ref,
            amount=amount,
            start_sec=start_sec,
            end_sec=end_sec,
            revision=previous["revision"] + 1 if previous else 1,
        )
        return CommandPlan(
            {"window_id": window_id},
            (Event("ResourceWindowReserved", value, command.source, CATEGORY_SYSTEM),),
            changed_refs=(
                f"resource-window:{window_id}",
                f"resource-account:{self.account_ref(resource_id, holder_ref)}",
            ),
        )

    def release_window_plan(self, command, window_id):
        row = self.windows.get(window_id)
        if not row:
            raise CommandRejected(
                "resource_window_not_found", "known capacity promise required"
            )
        if row["status"] == "released":
            return CommandPlan({"window_id": window_id})
        return CommandPlan(
            {"window_id": window_id},
            (
                Event(
                    "ResourceWindowReleased",
                    {"window_id": window_id, "revision": row["revision"]},
                    command.source,
                    CATEGORY_SYSTEM,
                ),
            ),
            changed_refs=(
                f"resource-window:{window_id}",
                f"resource-account:{self.account_ref(row['resource_id'], row['holder_ref'])}",
            ),
        )

    def _on_window(self, event):
        p = event.payload
        previous = self.windows.get(p["window_id"])
        expected = previous["revision"] + 1 if previous else 1
        if (
            p["revision"] != expected
            or previous
            and (
                previous["status"] != "reserved"
                or previous["resource_id"] != p["resource_id"]
                or previous["holder_ref"] != p["holder_ref"]
            )
        ):
            raise ValueError("resource window revision or identity mismatch")
        history = deepcopy(previous["history"]) if previous else []
        history.append({**deepcopy(p), "at_sec": event.at_sec})
        self.windows[p["window_id"]] = {
            **deepcopy(p),
            "status": "reserved",
            "history": history,
        }

    def _on_window_released(self, event):
        row = self.windows[event.payload["window_id"]]
        if row["revision"] != event.payload["revision"]:
            raise ValueError("stale resource window release")
        row["status"] = "released"
        row["history"].append({"action": "released", "at_sec": event.at_sec})
