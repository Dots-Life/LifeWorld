"""Passenger connections use actual boarding and arrival boundaries."""

from copy import deepcopy
from dataclasses import replace

from ..core.events import Event
from ..kernel import CommandEnvelope, CommandPlan, CommandRejected, ScheduleRequest


def combine(result, *plans):
    return CommandPlan(
        result=result,
        events=tuple(e for p in plans for e in p.events),
        schedules=tuple(s for p in plans for s in p.schedules),
        changed_refs=tuple(dict.fromkeys(r for p in plans for r in p.changed_refs)),
        effects=tuple(e for p in plans for e in p.effects),
    )


class ItineraryMixin:
    def register_itineraries(self):
        self.itineraries = {}
        self.active_itineraries_by_trip = {}
        registry = self.ctx.kernel.registry
        for suffix, handler in (
            ("plan", self._plan_itinerary),
            ("start", self._start_itinerary),
            ("cancel", self._cancel_itinerary),
            ("boundary", self._itinerary_boundary),
        ):
            registry.register_command("mobility.itinerary." + suffix, handler)
        registry.register_query("mobility.itinerary.read", self._read_itinerary)
        for name in (
            "ItineraryPlanned",
            "ItineraryStarted",
            "ItineraryLegChanged",
            "ItineraryEnded",
        ):
            self.ctx.bus.subscribe(
                name, self._reduce_itinerary, subscriber_name=self.name, priority=5
            )
        for name in (
            "TransitTripDeparted",
            "TransitTripArrived",
            "TransitTripCancelled",
            "TransitTicketChanged",
        ):
            self.ctx.bus.subscribe(
                name, self._on_trip_boundary, subscriber_name=self.name, priority=10
            )
        registry.register_invariant(
            "itinerary_actual_participation", self._check_itineraries
        )

    def _itinerary_event(self, kind, row, **payload):
        return CommandPlan(
            events=(
                Event(
                    kind,
                    dict(
                        itinerary_id=row["itinerary_id"],
                        subject_ref=row["subject_ref"],
                        at_sec=self.ctx.clock.seconds(),
                        **payload,
                    ),
                    "system:mobility",
                ),
            ),
            changed_refs=("itinerary:" + row["itinerary_id"],),
        )

    def _validate_itinerary(self, command):
        from ..authoring.contracts import capability

        try:
            capability(command.kind, kind="command").validate_input(command.payload)
        except ValueError as exc:
            raise CommandRejected("invalid_itinerary", str(exc)) from exc
        if not command.actor_ref:
            raise CommandRejected("itinerary_forbidden", "actual passenger required")

    def _owned_itinerary(self, command):
        self._validate_itinerary(command)
        row = self.itineraries.get(command.payload["itinerary_id"])
        if not row:
            raise CommandRejected("itinerary_not_found", "known itinerary required")
        if row["subject_ref"] != command.actor_ref:
            raise CommandRejected(
                "itinerary_forbidden", "itinerary belongs to another passenger"
            )
        return row

    def _plan_itinerary(self, command):
        self._validate_itinerary(command)
        p = command.payload
        if p["itinerary_id"] in self.itineraries:
            raise CommandRejected("itinerary_exists", "itinerary identity already used")
        if not p["ticket_ids"] or len(set(p["ticket_ids"])) != len(p["ticket_ids"]):
            raise CommandRejected(
                "invalid_itinerary", "nonempty distinct tickets required"
            )
        transit, legs, previous = self.ctx.get_system("transit"), [], None
        for ticket_id in p["ticket_ids"]:
            ticket = transit.ticket(ticket_id)
            if (
                not ticket
                or ticket["subject_ref"] != command.actor_ref
                or ticket["status"] != "booked"
            ):
                raise CommandRejected("ticket_forbidden", "own unused tickets required")
            trip = transit.trip(ticket["trip_id"])
            if previous and (
                previous["destination"] != trip["origin"]
                or previous["expected_arrival_sec"] + p["min_connection_sec"]
                > trip["expected_departure_sec"] - trip["boarding_lead_sec"]
            ):
                raise CommandRejected(
                    "connection_unreachable", "declared connection cannot be reached"
                )
            legs.append(
                dict(
                    ticket_id=ticket_id,
                    trip_id=ticket["trip_id"],
                    status="pending",
                    actual_departure_sec=None,
                    actual_arrival_sec=None,
                    history=[],
                )
            )
            previous = trip
        row = dict(
            itinerary_id=p["itinerary_id"],
            subject_ref=command.actor_ref,
            status="planned",
            min_connection_sec=p["min_connection_sec"],
            legs=legs,
            started_at_sec=None,
            ended_at_sec=None,
            history=[],
        )
        return CommandPlan(
            dict(itinerary_id=p["itinerary_id"], status="planned"),
            (Event("ItineraryPlanned", dict(itinerary=row), "system:mobility"),),
            changed_refs=("itinerary:" + p["itinerary_id"],),
        )

    def _start_itinerary(self, command):
        row = self._owned_itinerary(command)
        if row["status"] != "planned":
            raise CommandRejected(
                "itinerary_state", "only a planned itinerary may start"
            )
        transit = self.ctx.get_system("transit")
        trips = [transit.trip(leg["trip_id"]) for leg in row["legs"]]
        now = self.ctx.clock.seconds()
        if (
            self.ctx.get_system("spatial").location_of(command.actor_ref)
            != trips[0]["origin"]
        ):
            raise CommandRejected(
                "location_unavailable",
                "passenger must actually be at the departure place",
            )
        ready = now
        for leg, trip in zip(row["legs"], trips):
            if (
                transit.ticket(leg["ticket_id"])["status"] != "booked"
                or trip["status"] != "scheduled"
                or ready > trip["expected_departure_sec"] - trip["boarding_lead_sec"]
            ):
                raise CommandRejected(
                    "connection_unreachable",
                    "ticket or current connection is unavailable",
                )
            ready = trip["expected_arrival_sec"] + row["min_connection_sec"]
        hold = self.ctx.get_system("resources").person_time_plan(
            command,
            command.actor_ref,
            "itinerary:" + row["itinerary_id"],
            now,
            trips[-1]["expected_arrival_sec"],
        )
        return combine(
            dict(itinerary_id=row["itinerary_id"], status="in_progress"),
            hold,
            self._itinerary_event("ItineraryStarted", row),
        )

    def _end_itinerary(self, command, row, status, reason):
        plans = [
            self._itinerary_event("ItineraryEnded", row, status=status, reason=reason)
        ]
        if row["status"] == "in_progress":
            plans.insert(
                0,
                self.ctx.get_system("resources").release_person_time_plan(
                    command, "itinerary:" + row["itinerary_id"]
                ),
            )
        return combine(dict(itinerary_id=row["itinerary_id"], status=status), *plans)

    def _cancel_itinerary(self, command):
        row = self._owned_itinerary(command)
        if row["status"] not in {"planned", "in_progress"} or any(
            leg["status"] == "aboard" for leg in row["legs"]
        ):
            raise CommandRejected(
                "itinerary_state",
                "a passenger aboard cannot cancel away their physical journey",
            )
        return self._end_itinerary(command, row, "cancelled", "passenger_cancelled")

    def _on_trip_boundary(self, event):
        if (
            event.type == "TransitTicketChanged"
            and event.payload["status"] != "cancelled"
        ):
            return
        phase = {"TransitTripDeparted": "board", "TransitTripArrived": "arrive"}.get(
            event.type, "cancel"
        )
        for ref in sorted(
            self.active_itineraries_by_trip.get(event.payload["trip_id"], ())
        ):
            row = self.itineraries[ref]
            for index, leg in enumerate(row["legs"]):
                if (
                    leg["trip_id"] != event.payload["trip_id"]
                    or event.type == "TransitTicketChanged"
                    and leg["ticket_id"] != event.payload["ticket_id"]
                ):
                    continue
                self.ctx.kernel.scheduler.schedule(
                    ScheduleRequest(
                        self.ctx.clock.seconds(),
                        CommandEnvelope(
                            "mobility.itinerary.boundary",
                            dict(
                                itinerary_id=row["itinerary_id"],
                                index=index,
                                phase=phase,
                            ),
                            source="system:mobility",
                        ),
                        self.name,
                        16 if phase == "arrive" else 18,
                        f"itinerary:{row['itinerary_id']}:{index}:{phase}",
                    )
                )

    def _itinerary_boundary(self, command):
        p = command.payload
        row = self.itineraries[p["itinerary_id"]]
        if row["status"] != "in_progress":
            return CommandPlan()
        index, phase = p["index"], p["phase"]
        leg = row["legs"][index]
        transit, spatial = (
            self.ctx.get_system("transit"),
            self.ctx.get_system("spatial"),
        )
        trip, now = transit.trip(leg["trip_id"]), self.ctx.clock.seconds()
        travel_ref = f"itinerary:{row['itinerary_id']}:{index}"
        if phase == "arrive":
            if leg["status"] != "aboard" or trip["status"] != "arrived":
                return CommandPlan()
            plans = [
                spatial.arrival_plan(
                    command, row["subject_ref"], trip["destination"], travel_ref
                ),
                self._itinerary_event(
                    "ItineraryLegChanged",
                    row,
                    index=index,
                    status="arrived",
                    reason="actual_arrival",
                ),
            ]
            if index == len(row["legs"]) - 1:
                plans.append(
                    self._end_itinerary(
                        command, row, "completed", "destination_reached"
                    )
                )
            elif row["legs"][index + 1]["status"] in {"missed", "cancelled"}:
                plans.append(
                    self._end_itinerary(
                        command, row, "disrupted", "connection_unavailable"
                    )
                )
            return combine({}, *plans)
        if leg["status"] != "pending":
            return CommandPlan()
        ready = (
            row["started_at_sec"]
            if index == 0
            else row["legs"][index - 1]["actual_arrival_sec"]
        )
        ready = (
            ready if ready is None or index == 0 else ready + row["min_connection_sec"]
        )
        if (
            phase == "board"
            and trip["status"] == "en_route"
            and trip["actual_departure_sec"] == now
            and ready is not None
            and ready <= now - trip["boarding_lead_sec"]
            and spatial.location_of(row["subject_ref"]) == trip["origin"]
            and transit.ticket(leg["ticket_id"])["status"] == "booked"
        ):
            return combine(
                {},
                transit._board_ticket(
                    replace(
                        command,
                        source="system:mobility",
                        payload=dict(
                            ticket_id=leg["ticket_id"],
                            subject_ref=row["subject_ref"],
                            itinerary_ref=row["itinerary_id"],
                        ),
                    )
                ),
                spatial.travel_plan(
                    command,
                    row["subject_ref"],
                    trip["origin"],
                    trip["destination"],
                    travel_ref,
                ),
                self._itinerary_event(
                    "ItineraryLegChanged",
                    row,
                    index=index,
                    status="aboard",
                    reason="actual_boarding",
                ),
            )
        if phase == "board" and trip["status"] != "en_route":
            return CommandPlan()
        if (
            phase == "cancel"
            and transit.ticket(leg["ticket_id"])["status"] != "cancelled"
        ):
            return CommandPlan()
        status = "cancelled" if phase == "cancel" else "missed"
        plans = [
            self._itinerary_event(
                "ItineraryLegChanged",
                row,
                index=index,
                status=status,
                reason="connection_" + status,
            )
        ]
        # A missed downstream leg does not teleport an already travelling passenger.
        if not any(item["status"] == "aboard" for item in row["legs"]):
            plans.append(
                self._end_itinerary(command, row, "disrupted", "connection_" + status)
            )
        return combine({}, *plans)

    def _read_itinerary(self, payload, actor_ref, resource_ref, constraints):
        row = deepcopy(self.itineraries.get(payload["itinerary_id"]))
        if not row or row["subject_ref"] != actor_ref:
            return {"itinerary": None}
        transit = self.ctx.get_system("transit")
        for leg in row["legs"]:
            leg["trip"] = transit.trip(leg["trip_id"])
            leg["ticket"] = transit.ticket(leg["ticket_id"])
        return {"itinerary": row}

    def _reduce_itinerary(self, event):
        p = event.payload
        if event.type == "ItineraryPlanned":
            self.itineraries[p["itinerary"]["itinerary_id"]] = deepcopy(p["itinerary"])
            return
        row = self.itineraries[p["itinerary_id"]]
        if p["subject_ref"] != row["subject_ref"]:
            raise ValueError("itinerary subject differs")
        if event.type == "ItineraryStarted":
            row.update(status="in_progress", started_at_sec=p["at_sec"])
            self._index_itinerary(row, True)
        elif event.type == "ItineraryEnded":
            row.update(status=p["status"], ended_at_sec=p["at_sec"])
            self._index_itinerary(row, False)
        else:
            leg = row["legs"][p["index"]]
            leg["status"] = p["status"]
            if p["status"] in {"aboard", "arrived"}:
                leg[
                    "actual_departure_sec"
                    if p["status"] == "aboard"
                    else "actual_arrival_sec"
                ] = p["at_sec"]
            leg["history"].append(deepcopy(p))
        row["history"].append(dict(kind=event.type, **deepcopy(p)))

    def _index_itinerary(self, row, active):
        for leg in row["legs"]:
            refs = self.active_itineraries_by_trip.setdefault(leg["trip_id"], set())
            if active:
                refs.add(row["itinerary_id"])
            else:
                refs.discard(row["itinerary_id"])
                if not refs:
                    self.active_itineraries_by_trip.pop(leg["trip_id"], None)

    def rebuild_itinerary_index(self):
        self.active_itineraries_by_trip = {}
        for row in self.itineraries.values():
            if row["status"] == "in_progress":
                self._index_itinerary(row, True)

    def _check_itineraries(self):
        for row in self.itineraries.values():
            hold = self.ctx.get_system("resources").hold_record(
                "itinerary:" + row["itinerary_id"]
            )
            if bool(hold and hold["status"] == "held") != (
                row["status"] == "in_progress"
            ):
                raise ValueError("itinerary and actual participation disagree")
