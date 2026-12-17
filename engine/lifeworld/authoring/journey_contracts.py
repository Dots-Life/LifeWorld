"""Separate ticket purchase, declared trips, actual boarding and connected travel."""

from .schema import object_schema as obj, array_schema as arr, nullable

S = {"type": "string"}
ID = {"type": "string", "minLength": 1}
TIME = {"type": "integer", "minimum": 0}
META = obj({}, extra=True)
TRIP = dict(
    trip_id=ID,
    operator_ref=ID,
    name=ID,
    origin=ID,
    destination=ID,
    mode={"type": "string", "enum": ["bus", "rail", "air", "ferry"]},
    departure_sec=TIME,
    arrival_sec=TIME,
    boarding_lead_sec=TIME,
    capacity_resource_id=ID,
)
RESOURCE_INPUTS = {
    **{
        f"transit.trip.{action}": (("trip_id", "trip:"),)
        for action in ("register", "forecast", "cancel", "read")
    },
    "transit.ticket.book": (("trip_id", "trip:"),),
    **{
        f"transit.ticket.{action}": (("ticket_id", "ticket:"),)
        for action in ("cancel", "read")
    },
    **{
        f"mobility.itinerary.{action}": (("itinerary_id", "itinerary:"),)
        for action in ("plan", "start", "cancel", "read")
    },
}


def extend_journey_contracts(add):
    errors = (
        "invalid_trip",
        "trip_forbidden",
        "trip_not_found",
        "trip_state",
        "trip_exists",
        "ticket_not_found",
        "ticket_forbidden",
        "ticket_state",
        "ticket_exists",
        "capacity_unavailable",
        "invalid_itinerary",
        "itinerary_forbidden",
        "itinerary_state",
        "itinerary_exists",
        "itinerary_not_found",
        "connection_unreachable",
        "location_unavailable",
        "resource_insufficient",
    )

    def command(name, owner, inputs, outputs):
        add(
            name,
            "command",
            owner,
            "以真实运力、票据和位置推进出行；预订不等于已经出发。",
            obj(inputs, inputs),
            obj(outputs, outputs),
            errors,
        )

    command("transit.trip.register", "transit", TRIP, dict(trip_id=ID, status=ID))
    command(
        "transit.trip.forecast",
        "transit",
        dict(
            trip_id=ID,
            expected_departure_sec=TIME,
            expected_arrival_sec=TIME,
            cause_ref=ID,
        ),
        dict(trip_id=ID, revision=TIME),
    )
    command(
        "transit.trip.cancel",
        "transit",
        dict(trip_id=ID, reason=ID),
        dict(trip_id=ID, status=ID),
    )
    command(
        "transit.ticket.book",
        "transit",
        dict(ticket_id=ID, trip_id=ID),
        dict(ticket_id=ID, status=ID),
    )
    command(
        "transit.ticket.cancel",
        "transit",
        dict(ticket_id=ID),
        dict(ticket_id=ID, status=ID),
    )
    command(
        "mobility.itinerary.plan",
        "mobility",
        dict(itinerary_id=ID, ticket_ids=arr(ID, maximum=8), min_connection_sec=TIME),
        dict(itinerary_id=ID, status=ID),
    )
    for action in ("start", "cancel"):
        command(
            "mobility.itinerary." + action,
            "mobility",
            dict(itinerary_id=ID),
            dict(itinerary_id=ID, status=ID),
        )
    for name, owner, key, output in (
        ("transit.trip.read", "transit", "trip_id", "trip"),
        ("transit.ticket.read", "transit", "ticket_id", "ticket"),
        ("mobility.itinerary.read", "mobility", "itinerary_id", "itinerary"),
    ):
        add(
            name,
            "query",
            owner,
            "读取当前出行安排及已发生历史。",
            obj({key: ID}, (key,)),
            obj({output: nullable(META)}, (output,)),
        )
