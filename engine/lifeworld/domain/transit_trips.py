"""Explicit trips and tickets, without simulating unobserved vehicle interiors."""

from copy import deepcopy
from dataclasses import replace
import math

from ..core.events import Event
from ..kernel import CommandEnvelope, CommandPlan, CommandRejected, ScheduleRequest


class TransitTripMixin:
    def register_trips(self):
        self.trips, self.tickets = {}, {}
        registry = self.ctx.kernel.registry
        for suffix, method in (
            ("trip.register", self._register_trip),
            ("trip.forecast", self._forecast_trip),
            ("trip.cancel", self._cancel_trip),
            ("trip.boundary", self._trip_boundary),
            ("ticket.book", self._book_ticket),
            ("ticket.cancel", self._cancel_ticket),
            ("ticket.board", self._board_ticket),
            ("trip.close_boarding", self._close_boarding),
        ):
            registry.register_command("transit." + suffix, method)
        registry.register_query("transit.trip.read", self._read_trip)
        registry.register_query("transit.ticket.read", self._read_ticket)
        for name in (
            "TransitTripRegistered",
            "TransitTripForecastChanged",
            "TransitTripDeparted",
            "TransitTripArrived",
            "TransitTripCancelled",
            "TransitTicketBooked",
            "TransitTicketChanged",
        ):
            self.ctx.bus.subscribe(
                name, self._reduce_trip, subscriber_name=self.name, priority=5
            )
        registry.register_invariant("trip_seats_and_history", self._check_trips)

    def trip(self, ref):
        return deepcopy(self.trips.get(ref))

    def ticket(self, ref):
        return deepcopy(self.tickets.get(ref))

    def _trip_event(self, kind, **payload):
        return Event(kind, deepcopy(payload), "system:transit")

    def _validate_trip(self, command):
        from ..authoring.contracts import capability

        try:
            capability(command.kind, kind="command").validate_input(command.payload)
        except ValueError as exc:
            raise CommandRejected("invalid_trip", str(exc)) from exc

    def _known_trip(self, ref):
        if ref not in self.trips:
            raise CommandRejected("trip_not_found", "declared trip required")
        return self.trips[ref]

    def _owned_trip(self, command):
        self._validate_trip(command)
        row = self._known_trip(command.payload["trip_id"])
        if command.actor_ref != row["operator_ref"]:
            raise CommandRejected("trip_forbidden", "actual trip operator required")
        return row

    def _trip_schedules(self, row):
        phases = (
            ("arrival",) if row["status"] == "en_route" else ("departure", "arrival")
        )
        return tuple(
            ScheduleRequest(
                row["expected_" + phase + "_sec"],
                CommandEnvelope(
                    "transit.trip.boundary",
                    dict(trip_id=row["trip_id"], phase=phase, revision=row["revision"]),
                    source="system:transit",
                ),
                self.name,
                15,
                f"trip:{row['trip_id']}:{row['revision']}:{phase}",
            )
            for phase in phases
        )

    def _register_trip(self, command):
        self._validate_trip(command)
        p = command.payload
        if p["trip_id"] in self.trips:
            raise CommandRejected("trip_exists", "trip identity is already used")
        if command.actor_ref != p["operator_ref"]:
            raise CommandRejected("trip_forbidden", "actual trip operator required")
        spatial = self.ctx.get_system("spatial")
        resource = self.ctx.get_system("capacity").get(p["capacity_resource_id"])
        if (
            not resource
            or resource["owner_ref"] != p["operator_ref"]
            or any(
                row["capacity_resource_id"] == p["capacity_resource_id"]
                for row in self.trips.values()
            )
        ):
            raise CommandRejected(
                "invalid_trip", "each trip requires a distinct operator-owned seat pool"
            )
        if (
            not spatial.place(p["origin"])
            or not spatial.place(p["destination"])
            or p["origin"] == p["destination"]
        ):
            raise CommandRejected(
                "invalid_trip",
                "distinct declared departure and arrival places required",
            )
        speed = {"bus": 100, "rail": 350, "air": 1000, "ferry": 80}[p["mode"]]
        minimum = max(
            1, math.ceil(spatial.distance(p["origin"], p["destination"]) / speed * 3600)
        )
        if (
            p["departure_sec"] - p["boarding_lead_sec"] < self.ctx.clock.seconds()
            or p["arrival_sec"] - p["departure_sec"] < minimum
        ):
            raise CommandRejected(
                "invalid_trip",
                "future boarding and physically feasible travel time required",
            )
        row = {
            **deepcopy(p),
            "status": "scheduled",
            "revision": 1,
            "expected_departure_sec": p["departure_sec"],
            "expected_arrival_sec": p["arrival_sec"],
            "actual_departure_sec": None,
            "actual_arrival_sec": None,
            "history": [],
        }
        return CommandPlan(
            dict(trip_id=p["trip_id"], status="scheduled"),
            (self._trip_event("TransitTripRegistered", trip=row),),
            self._trip_schedules(row),
            changed_refs=("trip:" + p["trip_id"],),
        )

    def _forecast_trip(self, command):
        row = self._owned_trip(command)
        p = command.payload
        if row["status"] not in {"scheduled", "en_route"}:
            raise CommandRejected(
                "trip_state", "terminal trip history cannot be revised"
            )
        departure = (
            row["actual_departure_sec"]
            if row["status"] == "en_route"
            else p["expected_departure_sec"]
        )
        if (
            p["expected_departure_sec"] != departure
            or departure < row["departure_sec"]
            or row["status"] == "scheduled"
            and departure < self.ctx.clock.seconds()
            or p["expected_arrival_sec"] <= max(self.ctx.clock.seconds(), departure)
        ):
            raise CommandRejected(
                "trip_state",
                "forecast cannot rewrite actual departure or backdate arrival",
            )
        duration = row["arrival_sec"] - row["departure_sec"]
        if p["expected_arrival_sec"] - departure < duration:
            raise CommandRejected(
                "trip_state",
                "forecast must preserve the trip's declared minimum running time",
            )
        revision = row["revision"] + 1
        updated = {**row, **p, "revision": revision}
        return CommandPlan(
            dict(trip_id=row["trip_id"], revision=revision),
            (
                self._trip_event(
                    "TransitTripForecastChanged",
                    **p,
                    operator_ref=row["operator_ref"],
                    revision=revision,
                ),
            ),
            self._trip_schedules(updated),
            changed_refs=("trip:" + row["trip_id"],),
        )

    def _ticket_event(self, row, status, itinerary_ref=""):
        return self._trip_event(
            "TransitTicketChanged",
            ticket_id=row["ticket_id"],
            subject_ref=row["subject_ref"],
            trip_id=row["trip_id"],
            operator_ref=self.trips[row["trip_id"]]["operator_ref"],
            status=status,
            itinerary_ref=itinerary_ref or row["itinerary_ref"],
            at_sec=self.ctx.clock.seconds(),
        )

    def _release_tickets(self, command, rows, status):
        events, changed = [], []
        capacity = self.ctx.get_system("capacity")
        for ticket in rows:
            trip = self.trips[ticket["trip_id"]]
            release = capacity._plan_release(
                replace(
                    command,
                    kind="capacity.release",
                    # A settled trip releases its own seats as the real operator;
                    # passenger cancellation has already verified the ticket owner.
                    actor_ref=command.actor_ref or trip["operator_ref"],
                    payload=dict(
                        resource_id=trip["capacity_resource_id"],
                        reservation_id="ticket:" + ticket["ticket_id"],
                    ),
                )
            )
            events.extend(
                (
                    *release.events,
                    self._ticket_event(
                        ticket,
                        status
                        if status != "arrival"
                        else (
                            "completed" if ticket["status"] == "boarded" else "no_show"
                        ),
                    ),
                )
            )
            changed.extend((*release.changed_refs, "ticket:" + ticket["ticket_id"]))
        return tuple(events), tuple(dict.fromkeys(changed))

    def _trip_boundary(self, command):
        p = command.payload
        row = self._known_trip(p["trip_id"])
        phase = p["phase"]
        expected = "scheduled" if phase == "departure" else "en_route"
        if (
            row["status"] != expected
            or row["revision"] != p["revision"]
            or self.ctx.clock.seconds() < row["expected_" + phase + "_sec"]
        ):
            return CommandPlan()
        name = "TransitTripDeparted" if phase == "departure" else "TransitTripArrived"
        events, changed, schedules = [], ["trip:" + row["trip_id"]], ()
        if phase == "arrival":
            released, refs = self._release_tickets(
                command,
                [
                    t
                    for t in self.tickets.values()
                    if t["trip_id"] == row["trip_id"]
                    and t["status"] in {"booked", "boarded"}
                ],
                "arrival",
            )
            events.extend(released)
            changed.extend(refs)
        else:
            schedules = (
                ScheduleRequest(
                    self.ctx.clock.seconds(),
                    CommandEnvelope(
                        "transit.trip.close_boarding",
                        dict(trip_id=row["trip_id"]),
                        source="system:transit",
                    ),
                    self.name,
                    20,
                    "close-boarding:" + row["trip_id"],
                ),
            )
        events.append(
            self._trip_event(
                name,
                trip_id=row["trip_id"],
                operator_ref=row["operator_ref"],
                at_sec=self.ctx.clock.seconds(),
                revision=row["revision"],
            )
        )
        return CommandPlan(
            events=tuple(events),
            schedules=schedules,
            changed_refs=tuple(dict.fromkeys(changed)),
        )

    def _cancel_trip(self, command):
        row = self._owned_trip(command)
        if row["status"] != "scheduled":
            raise CommandRejected(
                "trip_state",
                "an already departed trip cannot be erased by cancellation",
            )
        events, refs = self._release_tickets(
            command,
            [
                t
                for t in self.tickets.values()
                if t["trip_id"] == row["trip_id"] and t["status"] == "booked"
            ],
            "cancelled",
        )
        return CommandPlan(
            dict(trip_id=row["trip_id"], status="cancelled"),
            (
                *events,
                self._trip_event(
                    "TransitTripCancelled",
                    trip_id=row["trip_id"],
                    operator_ref=row["operator_ref"],
                    reason=command.payload["reason"],
                    at_sec=self.ctx.clock.seconds(),
                ),
            ),
            changed_refs=(*refs, "trip:" + row["trip_id"]),
        )

    def _book_ticket(self, command):
        self._validate_trip(command)
        p = command.payload
        trip = self._known_trip(p["trip_id"])
        if not command.actor_ref:
            raise CommandRejected("ticket_forbidden", "actual passenger required")
        if p["ticket_id"] in self.tickets or self.ctx.get_system("capacity").allocation(
            trip["capacity_resource_id"], "ticket:" + p["ticket_id"]
        ):
            raise CommandRejected("ticket_exists", "ticket identity is already used")
        if (
            trip["status"] != "scheduled"
            or self.ctx.clock.seconds()
            > trip["expected_departure_sec"] - trip["boarding_lead_sec"]
        ):
            raise CommandRejected(
                "trip_state", "trip is no longer accepting boarding reservations"
            )
        reserve = self.ctx.get_system("capacity")._plan_reserve(
            replace(
                command,
                kind="capacity.reserve",
                payload=dict(
                    resource_id=trip["capacity_resource_id"],
                    reservation_id="ticket:" + p["ticket_id"],
                    quantity=1,
                ),
            )
        )
        ticket = dict(
            ticket_id=p["ticket_id"],
            trip_id=p["trip_id"],
            subject_ref=command.actor_ref,
            status="booked",
            itinerary_ref="",
            booked_at_sec=self.ctx.clock.seconds(),
            history=[],
        )
        return CommandPlan(
            dict(ticket_id=p["ticket_id"], status="booked"),
            (*reserve.events, self._trip_event("TransitTicketBooked", ticket=ticket)),
            changed_refs=(*reserve.changed_refs, "ticket:" + p["ticket_id"]),
        )

    def _owned_ticket(self, command):
        self._validate_trip(command)
        row = self.tickets.get(command.payload["ticket_id"])
        if not row:
            raise CommandRejected("ticket_not_found", "known ticket required")
        if row["subject_ref"] != command.actor_ref:
            raise CommandRejected(
                "ticket_forbidden", "ticket belongs to another passenger"
            )
        return row

    def _cancel_ticket(self, command):
        row = self._owned_ticket(command)
        if row["status"] != "booked":
            raise CommandRejected(
                "ticket_state", "only an unused reservation may be cancelled"
            )
        events, refs = self._release_tickets(command, [row], "cancelled")
        return CommandPlan(
            dict(ticket_id=row["ticket_id"], status="cancelled"),
            events,
            changed_refs=refs,
        )

    def _board_ticket(self, command):
        p = command.payload
        row = self.tickets.get(p["ticket_id"])
        if (
            command.source != "system:mobility"
            or not row
            or row["subject_ref"] != p["subject_ref"]
            or row["status"] != "booked"
        ):
            raise CommandRejected(
                "ticket_forbidden", "boarding requires an actual passenger itinerary"
            )
        trip = self.trips[row["trip_id"]]
        if (
            trip["status"] != "en_route"
            or trip["actual_departure_sec"] != self.ctx.clock.seconds()
        ):
            raise CommandRejected(
                "trip_state", "boarding must match the actual departure boundary"
            )
        return CommandPlan(
            events=(self._ticket_event(row, "boarded", p["itinerary_ref"]),),
            changed_refs=("ticket:" + row["ticket_id"],),
        )

    def _close_boarding(self, command):
        trip = self._known_trip(command.payload["trip_id"])
        rows = [
            row
            for row in self.tickets.values()
            if row["trip_id"] == trip["trip_id"] and row["status"] == "booked"
        ]
        events, refs = self._release_tickets(command, rows, "no_show")
        return CommandPlan(events=events, changed_refs=refs)

    def _read_trip(self, payload, actor_ref, resource_ref, constraints):
        return {"trip": self.trip(payload["trip_id"])}

    def _read_ticket(self, payload, actor_ref, resource_ref, constraints):
        row = self.ticket(payload["ticket_id"])
        return {"ticket": row if row and row["subject_ref"] == actor_ref else None}

    def _reduce_trip(self, event):
        p, name = event.payload, event.type
        if name == "TransitTripRegistered":
            self.trips[p["trip"]["trip_id"]] = deepcopy(p["trip"])
        elif name == "TransitTicketBooked":
            self.tickets[p["ticket"]["ticket_id"]] = deepcopy(p["ticket"])
        elif name == "TransitTicketChanged":
            ticket = self.tickets[p["ticket_id"]]
            if (ticket["trip_id"], ticket["subject_ref"]) != (
                p["trip_id"],
                p["subject_ref"],
            ):
                raise ValueError("ticket lifecycle routing differs")
            ticket.update(status=p["status"], itinerary_ref=p["itinerary_ref"])
            ticket["history"].append(dict(kind=name, **deepcopy(p)))
        else:
            trip = self.trips[p["trip_id"]]
            if trip["operator_ref"] != p["operator_ref"]:
                raise ValueError("trip lifecycle routing differs")
            if name == "TransitTripForecastChanged":
                if p["revision"] != trip["revision"] + 1:
                    raise ValueError("trip forecast revision is not consecutive")
                trip.update(
                    {
                        key: p[key]
                        for key in (
                            "expected_departure_sec",
                            "expected_arrival_sec",
                            "revision",
                        )
                    }
                )
            elif name == "TransitTripDeparted":
                trip.update(status="en_route", actual_departure_sec=p["at_sec"])
            elif name == "TransitTripArrived":
                trip.update(status="arrived", actual_arrival_sec=p["at_sec"])
            else:
                trip["status"] = "cancelled"
            trip["history"].append(dict(kind=name, **deepcopy(p)))

    def _check_trips(self):
        if not self.trips and not self.tickets:
            return
        capacity = self.ctx.get_system("capacity")
        for row in self.tickets.values():
            trip = self.trips[row["trip_id"]]
            held = capacity.allocation(
                trip["capacity_resource_id"], "ticket:" + row["ticket_id"]
            )
            if held != (1 if row["status"] in {"booked", "boarded"} else 0):
                raise ValueError("ticket and actual seat capacity disagree")
        for row in self.trips.values():
            if row["actual_arrival_sec"] is not None and (
                row["actual_departure_sec"] is None
                or row["actual_arrival_sec"] <= row["actual_departure_sec"]
            ):
                raise ValueError("trip arrival must follow real departure")
