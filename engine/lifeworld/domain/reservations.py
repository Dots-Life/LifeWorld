"""Time-window resources, conflicts, capacity, booking, and cancellation."""

from __future__ import annotations
from copy import deepcopy
from dataclasses import replace
import hashlib
from ..core.base_system import BaseSystem
from ..core.business_time import validate_opening_hours
from .business_hours import opening_schedule
from ..core.business_truth import (
    BusinessLifecycle,
    BusinessProjection,
    BusinessRecordContract,
    scalar_field,
    BusinessStateEffect,
    event_trigger,
)
from ..core.events import CATEGORY_SYSTEM, Event, UserEvents
from ..kernel import CommandPlan, CommandRejected


class ReservationSystem(BaseSystem):
    name = "reservations"
    business_records = (
        BusinessRecordContract(
            "reservations.reservation",
            "reservation_id",
            (
                scalar_field("end_sec", "scalar.integer"),
                scalar_field("reservation_id", "scalar.identifier"),
                scalar_field("resource_id", "scalar.identifier"),
                scalar_field("start_sec", "scalar.integer"),
                scalar_field("status", "scalar.state"),
                scalar_field("user", "scalar.identifier"),
            ),
            BusinessLifecycle(
                "status",
                ("booked", "cancelled"),
                ("booked",),
                ("cancelled",),
                (
                    BusinessStateEffect(
                        event_trigger("ReservationCreated"), "", "booked", False
                    ),
                    BusinessStateEffect(
                        event_trigger("ReservationRescheduled"),
                        "booked",
                        "booked",
                        True,
                    ),
                    BusinessStateEffect(
                        event_trigger("ReservationCancelled"),
                        "booked",
                        "cancelled",
                        False,
                    ),
                ),
            ),
            (
                BusinessProjection(
                    "reservation.care.list",
                    "reservations[]",
                    (
                        "end_sec",
                        "reservation_id",
                        "resource_id",
                        "start_sec",
                        "status",
                        "user",
                    ),
                ),
                BusinessProjection(
                    "reservation.list",
                    "reservations[]",
                    (
                        "end_sec",
                        "reservation_id",
                        "resource_id",
                        "start_sec",
                        "status",
                        "user",
                    ),
                ),
            ),
        ),
    )

    def __init__(self, ctx):
        super().__init__(ctx)
        self.resources = {}
        self.reservations = {}
        self.background_pressure = {}

    def register(self):
        self.ctx.kernel.registry.register_commit_validator(
            "reservation_capacity_promises", self._validate_promises
        )
        for t, h in (
            ("ReservationResourceRegistered", self._on_resource),
            ("ReservationCreated", self._on_created),
            ("ReservationCancelled", self._on_cancelled),
            ("ReservationRescheduled", self._on_rescheduled),
        ):
            self.ctx.bus.subscribe(t, h, subscriber_name=self.name, priority=5)
        self.ctx.bus.subscribe(
            "ReservationBackgroundPressureChanged",
            self._on_background_pressure,
            subscriber_name=self.name,
            priority=5,
        )
        r = self.ctx.kernel.registry
        r.register_command("reservation.resource.register", self._plan_resource)
        r.register_command("reservation.create", self._plan_create)
        r.register_command("reservation.book", self._plan_book)
        r.register_command("reservation.cancel", self._plan_cancel)
        r.register_command("reservation.provider.cancel", self._plan_provider_cancel)
        r.register_command("reservation.calendar.add", self._plan_calendar_add)
        r.register_command('reservation.reschedule', self._plan_reschedule)
        r.register_query('reservation.reschedule.check', self._query_reschedule)
        r.register_command(
            "reservation.background.pressure", self._plan_background_pressure
        )
        r.register_query("reservation.availability.search", self._query_availability)
        r.register_query("reservation.list", self._query_list)
        r.register_query("reservation.care.list", self._query_care)

    def add_resource(
        self,
        resource_id,
        owner_ref,
        name,
        capacity=1,
        opening_hours=None,
        attributes=None,
    ):
        limit = (attributes or {}).get("max_booking_duration_minutes", 527040)
        if type(limit) is not int or not 1 <= limit <= 527040:
            raise ValueError("max_booking_duration_minutes must be 1..527040")
        attributes = deepcopy(attributes or {})
        ledger_id = attributes.get("ledger_resource_id", f"reservation:{resource_id}")
        ledger = self.ctx.get_system("resources")
        if "ledger_resource_id" in attributes and ledger_id not in ledger.definitions:
            raise ValueError(
                "reservation capacity binding must reference an existing ledger pool"
            )
        ledger.bootstrap_capacity_pool(ledger_id, owner_ref, int(capacity))
        self.resources[resource_id] = {
            "resource_id": resource_id,
            "owner_ref": owner_ref,
            "ledger_resource_id": ledger_id,
            "name": name,
            "capacity": max(1, int(capacity)),
            "opening_hours": validate_opening_hours(
                {"default": [[0, 24]]} if opening_hours is None else opening_hours
            ),
            "attributes": deepcopy(attributes or {}),
        }

    def _tenant_resource_allowed(self, resource, constraints):
        """Restrict provider-owned resources using v2 portal/scope bindings."""
        if not resource:
            return False
        mode = str(constraints.get("_tenant_mode", "")).strip()
        operator_ref = str(constraints.get("_tenant_operator_ref", "")).strip()
        institution_refs = {
            str(item) for item in constraints.get("_tenant_institution_refs", [])
        }
        owner_ref = str(resource.get("owner_ref", "")).strip()
        attrs = resource.get("attributes") or {}
        institution_ref = str(attrs.get("institution_ref", "")).strip()
        if mode == "provider_portal":
            return bool(operator_ref) and (
                owner_ref == operator_ref
                or owner_ref in institution_refs
                or institution_ref in institution_refs
            )
        scope = constraints.get("_tenant_provider_scope") or {}
        refs = {str(item) for item in scope.get("organization_refs", [])}
        kinds = {str(item) for item in scope.get("organization_kinds", [])}
        scoped_institutions = {str(item) for item in scope.get("institution_refs", [])}
        if not refs and not kinds and not scoped_institutions:
            return True
        if owner_ref in refs or institution_ref in scoped_institutions:
            return True
        provider_ref = str(attrs.get("organization_ref", "") or owner_ref)
        organization_system = (
            self.ctx.get_system("organizations")
            if self.ctx.has_system("organizations")
            else None
        )
        organization = (
            organization_system.get(provider_ref) if organization_system else None
        )
        return bool(organization and organization.get("kind") in kinds)

    def _overlaps(self, a0, a1, b0, b1):
        return a0 < b1 and b0 < a1

    def _within_opening_hours(self, resource, start_sec, end_sec):
        return opening_schedule(self.ctx, resource["opening_hours"]).covers(
            self.ctx.clock.at(start_sec), self.ctx.clock.at(end_sec)
        )

    def _background_occupied(self, resource_id, start_sec, *, zone=None):
        pressure = self.background_pressure.get(resource_id)
        resource = self.resources.get(resource_id)
        if not pressure or not resource:
            return 0
        zone = zone or opening_schedule(self.ctx, resource["opening_hours"]).zone
        moment = self.ctx.clock.at(start_sec).astimezone(zone)
        ratio = float(pressure.get("base_occupancy", 0))
        hourly = pressure.get("hour_profile") or {}
        weekdays = pressure.get("weekday_profile") or {}
        ratio *= float(hourly.get(str(moment.hour), hourly.get(moment.hour, 1.0)))
        ratio *= float(
            weekdays.get(str(moment.weekday()), weekdays.get(moment.weekday(), 1.0))
        )
        expected = max(0.0, min(1.0, ratio)) * int(resource["capacity"])
        occupied = int(expected)
        fraction = expected - occupied
        process_id = str(pressure.get("process_id", ""))
        digest = hashlib.sha256(
            f"{self.ctx.rng.seed}:{process_id}:{resource_id}:{start_sec // 3600}".encode()
        ).digest()
        return min(
            int(resource["capacity"]),
            occupied + (int.from_bytes(digest[:8], "big") / 2**64 < fraction),
        )

    def available(self, resource_id, start_sec, end_sec, *, exclude_reservation_id=""):
        resource = self.resources.get(resource_id)
        if (
            not resource
            or start_sec < self.ctx.clock.seconds()
            or end_sec <= start_sec
            or end_sec - start_sec
            > int(resource["attributes"].get("max_booking_duration_minutes", 527040))
            * 60
            or not self._within_opening_hours(resource, start_sec, end_sec)
        ):
            return False
        if self.ctx.has_system("organizations"):
            organization = self.ctx.get_system("organizations")
            if organization.get(
                resource["owner_ref"]
            ) and not organization.operational_available(
                resource["owner_ref"], start_sec, end_sec
            ):
                return False
        asset_ref = resource["attributes"].get("asset_ref")
        if asset_ref:
            assets = self.ctx.get_system("assets")
            if not assets.covers(
                asset_ref, resource["owner_ref"], "use", start_sec, end_sec
            ) or not assets.operational_available(asset_ref, start_sec, end_sec):
                return False
        ledger = self.ctx.get_system("resources")
        changes = ledger.window_changes(
            resource["ledger_resource_id"],
            resource["owner_ref"],
            start_sec,
            end_sec,
            exclude_window_id=f"reservation:{exclude_reservation_id}"
            if exclude_reservation_id
            else "",
        )
        unbounded = ledger.unbounded_held(
            resource["ledger_resource_id"], resource["owner_ref"]
        )
        zone = None
        if resource_id in self.background_pressure:
            for boundary in range((start_sec // 3600 + 1) * 3600, end_sec, 3600):
                changes.setdefault(boundary, 0)
            zone = opening_schedule(self.ctx, resource["opening_hours"]).zone
            # Hour/weekday multipliers follow the resource's civil time, whose
            # hour boundaries may differ from bins anchored at the World epoch.
            cursor = start_sec
            while cursor < end_sec:
                local = self.ctx.clock.at(cursor).astimezone(zone)
                step = 3600 - (local.minute * 60 + local.second)
                cursor += step
                if cursor < end_sec:
                    changes.setdefault(cursor, 0)
        active = 0
        for at_sec in sorted(changes):
            active += changes[at_sec]
            if at_sec == end_sec:
                break
            if (
                unbounded
                + active
                + self._background_occupied(resource_id, at_sec, zone=zone)
                >= resource["capacity"]
            ):
                return False
        return True

    def _plan_resource(self, command):
        p = command.payload
        if p.get("resource_id") in self.resources:
            raise CommandRejected(
                "reservation_resource_exists", "resource identity already registered"
            )
        if (
            not str(p.get("resource_id", "")).strip()
            or not str(p.get("name", "")).strip()
        ):
            raise CommandRejected(
                "invalid_reservation_resource", "resource_id and name required"
            )
        if not self._tenant_resource_allowed(p, command.authorization):
            raise CommandRejected(
                "reservation_tenant_violation", "resource is outside the app tenant"
            )
        try:
            opening_schedule(self.ctx, p.get("opening_hours", {"default": [[0, 24]]}))
            limit = (p.get("attributes") or {}).get(
                "max_booking_duration_minutes", 527040
            )
            if type(limit) is not int or not 1 <= limit <= 527040:
                raise ValueError("max_booking_duration_minutes must be 1..527040")
        except ValueError as exc:
            raise CommandRejected("invalid_opening_hours", str(exc)) from exc
        ledger = self.ctx.get_system("resources")
        attrs = p.get("attributes") or {}
        ledger_id = attrs.get("ledger_resource_id", f"reservation:{p['resource_id']}")
        if "ledger_resource_id" in attrs and ledger_id not in ledger.definitions:
            raise CommandRejected(
                "capacity_pool_conflict",
                "capacity binding must reference an existing ledger pool",
            )
        pool_events = ledger.capacity_pool_events(
            ledger_id, p.get("owner_ref", ""), p.get("capacity", 1), command.source
        )
        return CommandPlan(
            {"resource_id": p["resource_id"]},
            (
                *pool_events,
                Event(
                    "ReservationResourceRegistered",
                    dict(p),
                    command.source,
                    CATEGORY_SYSTEM,
                ),
            ),
            changed_refs=(f"reservation-resource:{p['resource_id']}",),
        )

    def _plan_book(self, command):
        p = command.payload
        try:
            start = self.ctx.clock.parse_datetime(
                p["start_at"], label="reservation.start_at"
            )
            duration = p["duration_minutes"]
            if type(duration) is not int or not 1 <= duration <= 527040:
                raise ValueError("duration must be 1..527040 minutes")
            start_sec = self.ctx.clock.sec_of(start)
        except (KeyError, TypeError, ValueError) as exc:
            raise CommandRejected(
                "invalid_reservation_time", "valid start time and duration required"
            ) from exc
        payload = {
            k: deepcopy(v)
            for k, v in p.items()
            if k not in {"start_at", "duration_minutes"}
        }
        payload.update(start_sec=start_sec, end_sec=start_sec + duration * 60)
        return self._plan_create(replace(command, payload=payload))

    def _plan_create(self, command):
        p = command.payload
        if p.get("kind") in {
            "home_service",
            "installation",
            "home_care",
            "inspection",
        } and command.kind not in {"service.visit.book", "service.visit.dispatch"}:
            raise CommandRejected(
                "service_admission_required",
                "actual service work must be accepted by the service owner",
            )
        metadata = p.get("metadata", {})
        if type(metadata) is not dict or (
            "service_type" in metadata and type(metadata["service_type"]) is not str
        ):
            raise CommandRejected(
                "invalid_reservation_metadata", "service_type must be a string"
            )
        rid = str(p.get("resource_id", ""))
        start = int(p.get("start_sec", -1))
        end = int(p.get("end_sec", -1))
        if not self._tenant_resource_allowed(
            self.resources.get(rid), command.authorization
        ):
            raise CommandRejected(
                "reservation_tenant_violation", "resource is outside the app tenant"
            )
        if not self.available(rid, start, end):
            raise CommandRejected("slot_unavailable", "requested time is unavailable")
        reservation_id = str(
            p.get("reservation_id") or f"res-{command.command_id[:12]}"
        )
        if reservation_id in self.reservations:
            raise CommandRejected(
                "reservation_id_conflict", "reservation identity already exists"
            )
        value = {
            "reservation_id": reservation_id,
            "resource_id": rid,
            "organization_ref": self.resources[rid]["owner_ref"],
            "user": command.actor_ref,
            "start_sec": start,
            "end_sec": end,
            "title": str(p.get("title", self.resources[rid]["name"])),
            "kind": str(p.get("kind", "appointment")),
            "metadata": dict(p.get("metadata") or {}),
            "service_type": str(metadata.get("service_type", "")),
        }
        window = self.window_plan(command, rid, reservation_id, start, end)
        events = [
            *window.events,
            Event("ReservationCreated", value, command.source, CATEGORY_SYSTEM),
        ]
        if p.get("add_to_calendar", True):
            events.append(
                Event(
                    UserEvents.APPOINTMENT_MADE,
                    {
                        "user": command.actor_ref,
                        "title": value["title"],
                        "start_sec": start,
                        "end_sec": end,
                        "kind": value["kind"],
                        "reservation_id": reservation_id,
                    },
                    command.source,
                    "user",
                )
            )
        return CommandPlan(
            {
                "status": "booked",
                "reservation_id": reservation_id,
                "start_at": self.ctx.clock.iso_at(start),
            },
            tuple(events),
            changed_refs=(
                *window.changed_refs,
                f"reservation:{reservation_id}",
                f"reservation-resource:{rid}",
            ),
        )

    def _changeable(self, rid, actor, constraints):
        row = self.reservations.get(rid)
        if not row or row['user'] != actor or row['status'] != 'booked':
            raise CommandRejected('reservation_unavailable', '未找到您的有效预约。')
        if row['kind'] in {'home_service', 'installation', 'home_care', 'inspection'}:
            raise CommandRejected('reservation_service_owned', '请通过服务订单办理改约。')
        if not self._tenant_resource_allowed(self.resources[row['resource_id']], constraints):
            raise CommandRejected('reservation_tenant_violation', '该预约不属于当前服务。')
        return row

    def _query_reschedule(self, payload, actor_ref, resource_ref, constraints):
        row = self._changeable(payload['reservation_id'], actor_ref, constraints)
        return {'available': self.available(row['resource_id'], payload['start_sec'], payload['end_sec'],
                    exclude_reservation_id=row['reservation_id'])}

    def _plan_reschedule(self, command):
        p = command.payload
        row = self._changeable(p['reservation_id'], command.actor_ref, command.authorization)
        if not self.available(row['resource_id'], p['start_sec'], p['end_sec'], exclude_reservation_id=row['reservation_id']):
            raise CommandRejected('slot_unavailable', '新的时段不可用，请调整安排。')
        window = self.window_plan(command, row['resource_id'], row['reservation_id'], p['start_sec'], p['end_sec'], replace_existing=True)
        data = {**p, 'user': row['user'], 'organization_ref': row['organization_ref'],
                'schedule_revision': row.get('schedule_revision', 1) + 1}
        return CommandPlan({'reservation_id': row['reservation_id'], 'status': 'booked'},
            (*window.events, Event('ReservationRescheduled', data, command.source, CATEGORY_SYSTEM)),
            changed_refs=(*window.changed_refs, 'reservation:' + row['reservation_id']))

    def _plan_calendar_add(self, command):
        rid = command.payload['reservation_id']
        row = self.reservations.get(rid)
        if not row or row['user'] != command.actor_ref or row['status'] == 'cancelled':
            raise CommandRejected('reservation_unavailable', '未找到您的有效预约。')
        if not self._tenant_resource_allowed(self.resources[row['resource_id']], command.authorization):
            raise CommandRejected('reservation_tenant_violation', '该预约不属于当前服务。')
        return CommandPlan({'reservation_id': rid, 'status': 'added'}, (
            Event(UserEvents.APPOINTMENT_MADE, {k: row[k] for k in
                ('user', 'title', 'start_sec', 'end_sec', 'kind', 'reservation_id')}, command.source, 'user'),
        ), changed_refs=(f'calendar:user:{command.actor_ref}',))

    def window_plan(
        self,
        command,
        resource_id,
        reservation_id,
        start_sec,
        end_sec,
        *,
        replace_existing=False,
    ):
        resource = self.resources[resource_id]
        return self.ctx.get_system("resources").window_plan(
            command,
            window_id=f"reservation:{reservation_id}",
            resource_id=resource["ledger_resource_id"],
            holder_ref=resource["owner_ref"],
            amount=1,
            start_sec=start_sec,
            end_sec=end_sec,
            replace_existing=replace_existing,
        )

    def _plan_cancel(self, command):
        rid = str(command.payload.get("reservation_id", ""))
        row = self.reservations.get(rid)
        if row and row.get("kind") in {
            "home_service",
            "installation",
            "home_care",
            "inspection",
        }:
            return self.ctx.get_system("service_execution")._cancel_visit(command)
        return self._plan_cancel_record(command)

    def _plan_cancel_record(self, command):
        rid = str(command.payload.get("reservation_id", ""))
        value = self.reservations.get(rid)
        if (
            not value
            or value["user"] != command.actor_ref
            or value["status"] != "booked"
        ):
            raise CommandRejected("reservation_not_found", "reservation unavailable")
        if not self._tenant_resource_allowed(
            self.resources.get(value["resource_id"]), command.authorization
        ):
            raise CommandRejected(
                "reservation_tenant_violation", "resource is outside the app tenant"
            )
        return self._cancel_record_plan(command, value)

    def _plan_provider_cancel(self, command):
        """Release the provider's own reservation without impersonating its guest."""
        rid = str(command.payload.get("reservation_id", ""))
        value = self.reservations.get(rid)
        resource = self.resources.get(value["resource_id"]) if value else None
        if not resource or command.actor_ref != resource["owner_ref"]:
            raise CommandRejected("reservation_provider_forbidden", "只有预约所属机构可以取消。")
        if value["kind"] in {"home_service", "installation", "home_care", "inspection"}:
            raise CommandRejected("reservation_service_owned", "请通过服务订单办理取消。")
        if not self._tenant_resource_allowed(resource, command.authorization):
            raise CommandRejected("reservation_tenant_violation", "resource is outside the app tenant")
        if value["status"] == "cancelled":
            return CommandPlan({"status": "cancelled", "reservation_id": rid})
        if value["status"] != "booked":
            raise CommandRejected("reservation_not_found", "reservation unavailable")
        return self._cancel_record_plan(command, value)

    def _cancel_record_plan(self, command, value):
        rid = value["reservation_id"]
        release = self.ctx.get_system("resources").release_window_plan(
            command, f"reservation:{rid}"
        )
        return CommandPlan(
            {"status": "cancelled", "reservation_id": rid},
            (
                *release.events,
                Event(
                    "ReservationCancelled",
                    {
                        "reservation_id": rid,
                        "user": value["user"],
                        "organization_ref": self.resources[value["resource_id"]][
                            "owner_ref"
                        ],
                    },
                    command.source,
                    CATEGORY_SYSTEM,
                ),
            ),
            changed_refs=(
                f"reservation:{rid}",
                f"reservation-resource:{value['resource_id']}",
            ),
        )

    def _plan_background_pressure(self, command):
        p = command.payload
        rid = str(p.get("resource_id", ""))
        if rid not in self.resources:
            raise CommandRejected(
                "reservation_resource_not_found", "resource unavailable"
            )
        if not self._tenant_resource_allowed(
            self.resources.get(rid), command.authorization
        ):
            raise CommandRejected(
                "reservation_tenant_violation", "resource is outside the app tenant"
            )
        occupancy = float(p.get("base_occupancy", -1))
        if not 0 <= occupancy <= 1:
            raise CommandRejected(
                "invalid_reservation_pressure", "occupancy must be between zero and one"
            )
        value = {
            "resource_id": rid,
            "base_occupancy": occupancy,
            "hour_profile": dict(p.get("hour_profile") or {}),
            "weekday_profile": dict(p.get("weekday_profile") or {}),
            "process_id": str(p.get("process_id", "")),
        }
        return CommandPlan(
            {"resource_id": rid, "base_occupancy": occupancy},
            (
                Event(
                    "ReservationBackgroundPressureChanged",
                    value,
                    command.source,
                    CATEGORY_SYSTEM,
                ),
            ),
            changed_refs=(f"reservation-resource:{rid}",),
        )

    def _on_resource(self, event):
        p = event.payload
        self.add_resource(
            p["resource_id"],
            p.get("owner_ref", ""),
            p["name"],
            p.get("capacity", 1),
            p.get("opening_hours"),
            p.get("attributes"),
        )

    def _on_created(self, event):
        self.reservations[event.payload["reservation_id"]] = {
            **deepcopy(event.payload),
            "status": "booked",
            "created_at": self.ctx.clock.iso(),
        }

    def _on_cancelled(self, event):
        self.reservations[event.payload["reservation_id"]]["status"] = "cancelled"

    def _on_rescheduled(self, event):
        p = event.payload
        row = self.reservations[p["reservation_id"]]
        row.update(start_sec=p["start_sec"], end_sec=p["end_sec"], schedule_revision=p['schedule_revision'])
        row["metadata"].update(
            start_sec=p["start_sec"],
            end_sec=p["end_sec"],
            start_at=self.ctx.clock.iso_at(p["start_sec"]),
            end_at=self.ctx.clock.iso_at(p["end_sec"]),
        )

    def _on_background_pressure(self, event):
        self.background_pressure[event.payload["resource_id"]] = deepcopy(event.payload)

    def _query_availability(self, payload, actor_ref, resource_ref, constraints):
        del actor_ref, resource_ref
        rid = str(payload.get("resource_id", ""))
        start = int(payload.get("start_sec", -1))
        end = int(payload.get("end_sec", -1))
        resource = self.resources.get(rid)
        if not self._tenant_resource_allowed(resource, constraints):
            return {"resource": None, "available": False}
        return {
            "resource": deepcopy(resource),
            "available": self.available(rid, start, end),
        }

    def _query_list(self, payload, actor_ref, resource_ref, constraints):
        del payload, resource_ref
        return {
            "reservations": [
                {
                    **deepcopy(value),
                    "start_at": self.ctx.clock.iso_at(value["start_sec"]),
                    "end_at": self.ctx.clock.iso_at(value["end_sec"]),
                }
                for value in self.reservations.values()
                if value["user"] == actor_ref
                and self._tenant_resource_allowed(
                    self.resources.get(value["resource_id"]), constraints
                )
            ]
        }

    def _query_care(self, payload, actor_ref, resource_ref, constraints):
        jobs = self.ctx.kernel.query_truth("service.care_job.list", {}, actor_ref)[
            "jobs"
        ]
        ids = {row["reservation_id"] for row in jobs}
        result = self._query_list(payload, actor_ref, resource_ref, constraints)
        return {
            "reservations": [
                row for row in result["reservations"] if row["reservation_id"] in ids
            ]
        }

    def _validate_promises(self):
        ledger = self.ctx.get_system("resources")
        for rid, row in self.reservations.items():
            window = ledger.window(f"reservation:{rid}")
            resource = self.resources[row["resource_id"]]
            if (
                not window
                or window["resource_id"] != resource["ledger_resource_id"]
                or window["holder_ref"] != resource["owner_ref"]
                or window["amount"] != 1
                or (window["start_sec"], window["end_sec"])
                != (row["start_sec"], row["end_sec"])
                or window["status"]
                != ("released" if row["status"] == "cancelled" else "reserved")
            ):
                raise CommandRejected(
                    "reservation_ledger_mismatch",
                    "reservation must carry its exact owner-held capacity promise",
                )

    def snapshot(self):
        return {
            "resources": deepcopy(self.resources),
            "reservations": deepcopy(self.reservations),
            "background_pressure": deepcopy(self.background_pressure),
        }

    def restore(self, state):
        self.resources = deepcopy(state.get("resources", {}))
        self.reservations = deepcopy(state.get("reservations", {}))
        self.background_pressure = deepcopy(state.get("background_pressure", {}))
