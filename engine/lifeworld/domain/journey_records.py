"""Declared trip, ticket and passenger lifecycle projections."""

from ..core.business_truth import (
    BusinessLifecycle,
    BusinessProjection,
    BusinessRecordContract,
    BusinessStateEffect,
    event_trigger,
    scalar_field,
)


def record(owner, kind, identity, fields, initial, terminal, transitions):
    fields = {**fields, identity: "identifier", "status": "state"}
    effects = tuple(
        BusinessStateEffect(event_trigger(event), before, after, False)
        for before, after, event in sorted(transitions)
    )
    return BusinessRecordContract(
        owner + "." + kind,
        identity,
        tuple(
            scalar_field(key, "scalar." + value)
            for key, value in sorted(fields.items())
        ),
        BusinessLifecycle(
            "status",
            tuple(
                sorted(
                    {
                        state
                        for before, after, event in transitions
                        for state in (before, after)
                        if state
                    }
                )
            ),
            (initial,),
            tuple(sorted(terminal)),
            effects,
        ),
        (
            BusinessProjection(
                owner + "." + kind + ".read", kind, tuple(sorted(fields))
            ),
        ),
    )


TRIP = record(
    "transit",
    "trip",
    "trip_id",
    dict(operator_ref="identifier", origin="identifier", destination="identifier"),
    "scheduled",
    ("arrived", "cancelled"),
    (
        ("", "scheduled", "TransitTripRegistered"),
        ("scheduled", "en_route", "TransitTripDeparted"),
        ("scheduled", "cancelled", "TransitTripCancelled"),
        ("en_route", "arrived", "TransitTripArrived"),
    ),
)
TICKET = record(
    "transit",
    "ticket",
    "ticket_id",
    dict(subject_ref="identifier", trip_id="identifier"),
    "booked",
    ("cancelled", "completed", "no_show"),
    (
        ("", "booked", "TransitTicketBooked"),
        *(
            ("booked", status, "TransitTicketChanged")
            for status in ("boarded", "cancelled", "no_show")
        ),
        ("boarded", "completed", "TransitTicketChanged"),
    ),
)
ITINERARY = record(
    "mobility",
    "itinerary",
    "itinerary_id",
    dict(subject_ref="identifier"),
    "planned",
    ("cancelled", "completed", "disrupted"),
    (
        ("", "planned", "ItineraryPlanned"),
        ("planned", "in_progress", "ItineraryStarted"),
        ("planned", "cancelled", "ItineraryEnded"),
        *(
            ("in_progress", status, "ItineraryEnded")
            for status in ("cancelled", "completed", "disrupted")
        ),
    ),
)
