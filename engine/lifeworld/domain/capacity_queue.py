"""Capacity owner admits queued work; consumers start only after the grant fact."""

from copy import deepcopy

from ..core.events import Event, CATEGORY_SYSTEM
from ..kernel import CommandEnvelope, CommandPlan, CommandRejected, ScheduleRequest


class CapacityQueueMixin:
    def register_queue(self):
        self.ctx.bus.subscribe(
            "ResourceWindowReleased",
            self._on_window_change,
            subscriber_name=self.name,
            priority=5,
        )
        self.ctx.bus.subscribe(
            "ResourceWindowReserved",
            self._on_window_change,
            subscriber_name=self.name,
            priority=5,
        )
        for name, handler in (
            ("CapacityRequested", self._on_requested),
            ("CapacityReleaseRequested", self._on_release_requested),
        ):
            self.ctx.bus.subscribe(name, handler, subscriber_name=self.name, priority=5)
        self.ctx.kernel.registry.register_command(
            "capacity.request", self._plan_request
        )
        self.ctx.kernel.registry.register_command("capacity.drain", self._plan_drain)

    def _on_window_change(self, event):
        ledger = self.ctx.get_system("resources")
        window = ledger.window(event.payload["window_id"])
        if not window:
            return
        for rid, row in self.resources.items():
            if self._typed_resource_id(rid) == window["resource_id"] and row["queue"]:
                self._schedule_capacity(rid)

    def allocation(self, resource_id, reservation_id):
        resource = self.resources.get(resource_id)
        return int(resource["allocated"].get(reservation_id, 0)) if resource else 0

    def request_plan(self, command, resource_id, reservation_id, quantity=1):
        resource = self.resources.get(resource_id)
        if (
            not resource
            or not reservation_id
            or type(quantity) is not int
            or not 0 < quantity <= resource["capacity"]
        ):
            raise CommandRejected(
                "invalid_capacity_request",
                "known resource and feasible positive quantity required",
            )
        existing = resource["queue"].get(reservation_id)
        allocated = self.allocation(resource_id, reservation_id)
        if existing or allocated:
            principal = (
                existing["principal_ref"]
                if existing
                else resource["allocation_principals"][reservation_id]
            )
            if principal != self._principal(command) or quantity != (
                existing["quantity"] if existing else allocated
            ):
                raise CommandRejected(
                    "capacity_request_conflict", "request quantity cannot change"
                )
            return CommandPlan(
                {
                    "resource_id": resource_id,
                    "reservation_id": reservation_id,
                    "status": "queued" if existing else "allocated",
                }
            )
        value = dict(
            resource_id=resource_id,
            reservation_id=reservation_id,
            quantity=quantity,
            owner_ref=resource["owner_ref"],
            principal_ref=self._principal(command),
        )
        return CommandPlan(
            {
                "resource_id": resource_id,
                "reservation_id": reservation_id,
                "status": "queued",
            },
            (Event("CapacityRequested", value, command.source, CATEGORY_SYSTEM),),
            changed_refs=(f"resource:{resource_id}",),
        )

    def release_request(self, resource_id, reservation_id, source):
        if resource_id not in self.resources:
            raise CommandRejected("invalid_release", "known resource required")
        return Event(
            "CapacityReleaseRequested",
            dict(resource_id=resource_id, reservation_id=reservation_id),
            source,
            CATEGORY_SYSTEM,
        )

    def _plan_request(self, command):
        p = command.payload
        return self.request_plan(
            command,
            p.get("resource_id", ""),
            p.get("reservation_id", ""),
            p.get("quantity", 1),
        )

    def _schedule_capacity(self, resource_id, kind="capacity.drain", reservation_id=""):
        self.ctx.kernel.scheduler.schedule(
            ScheduleRequest(
                self.ctx.clock.seconds(),
                CommandEnvelope(
                    kind,
                    dict(resource_id=resource_id, reservation_id=reservation_id),
                    source="system:capacity",
                    aggregate_ref=f"resource:{resource_id}",
                ),
                self.name,
                4 if kind == "capacity.release" else 5,
                f"{kind}:{resource_id}:{reservation_id}",
            )
        )

    def _on_requested(self, event):
        p = event.payload
        resource = self.resources[p["resource_id"]]
        if (
            p["owner_ref"] != resource["owner_ref"]
            or p["reservation_id"] in resource["queue"]
            or p["reservation_id"] in resource["allocated"]
        ):
            raise ValueError("invalid capacity request identity")
        resource["queue"][p["reservation_id"]] = {
            **deepcopy(p),
            "requested_at_sec": event.at_sec,
        }
        self._schedule_capacity(p["resource_id"])

    def _on_release_requested(self, event):
        self._schedule_capacity(
            event.payload["resource_id"],
            "capacity.release",
            event.payload["reservation_id"],
        )

    def _plan_drain(self, command):
        rid = command.payload["resource_id"]
        resource = self.resources[rid]
        remaining = self.available(rid)
        events, refs = [], []
        # Dict insertion order is persisted. Strict FIFO avoids starvation of
        # larger requests; a non-fitting head waits for an actual release.
        for request in resource["queue"].values():
            if request["quantity"] > remaining:
                break
            plan = self._reserve_plan(
                command,
                rid,
                request["reservation_id"],
                request["quantity"],
                request["principal_ref"],
            )
            events.extend(plan.events)
            refs.extend(plan.changed_refs)
            remaining -= request["quantity"]
        granted = sum(e.type == "CapacityReserved" for e in events)
        schedules = ()
        if granted < len(resource["queue"]):
            boundary = self.ctx.get_system("resources").next_window_end(
                self._typed_resource_id(rid), resource["owner_ref"]
            )
            if boundary is not None:
                schedules = (
                    ScheduleRequest(
                        boundary,
                        CommandEnvelope(
                            "capacity.drain",
                            {"resource_id": rid},
                            source="system:capacity",
                            aggregate_ref=f"resource:{rid}",
                        ),
                        self.name,
                        5,
                        f"capacity-window-end:{rid}:{boundary}",
                    ),
                )
        return CommandPlan(
            {"granted": granted},
            tuple(events),
            schedules=schedules,
            changed_refs=tuple(sorted(set(refs))),
        )
