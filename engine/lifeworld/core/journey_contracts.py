"""Owned trip operations and passenger itinerary facts."""

JOURNEY_EVENTS = {
    "TransitTripRegistered": ("transit", dict(trip="object")),
    "TransitTripForecastChanged": (
        "transit",
        dict(
            trip_id="string",
            operator_ref="string",
            expected_departure_sec="integer",
            expected_arrival_sec="integer",
            cause_ref="string",
            revision="integer",
        ),
    ),
    "TransitTripDeparted": (
        "transit",
        dict(
            trip_id="string",
            operator_ref="string",
            at_sec="integer",
            revision="integer",
        ),
    ),
    "TransitTripArrived": (
        "transit",
        dict(
            trip_id="string",
            operator_ref="string",
            at_sec="integer",
            revision="integer",
        ),
    ),
    "TransitTripCancelled": (
        "transit",
        dict(
            trip_id="string", operator_ref="string", reason="string", at_sec="integer"
        ),
    ),
    "TransitTicketBooked": ("transit", dict(ticket="object")),
    "TransitTicketChanged": (
        "transit",
        dict(
            ticket_id="string",
            subject_ref="string",
            trip_id="string",
            operator_ref="string",
            status="string",
            itinerary_ref="string",
            at_sec="integer",
        ),
    ),
    "ItineraryPlanned": ("mobility", dict(itinerary="object")),
    "ItineraryStarted": (
        "mobility",
        dict(itinerary_id="string", subject_ref="string", at_sec="integer"),
    ),
    "ItineraryLegChanged": (
        "mobility",
        dict(
            itinerary_id="string",
            subject_ref="string",
            index="integer",
            status="string",
            at_sec="integer",
            reason="string",
        ),
    ),
    "ItineraryEnded": (
        "mobility",
        dict(
            itinerary_id="string",
            subject_ref="string",
            status="string",
            at_sec="integer",
            reason="string",
        ),
    ),
    "SpatialTravelStarted": (
        "spatial",
        dict(
            entity_ref="string",
            origin="string",
            destination="string",
            travel_ref="string",
            at_sec="integer",
        ),
    ),
    "SpatialPositionUnconfirmed": (
        "spatial",
        dict(
            entity_ref="string", travel_ref="string", reason="string", at_sec="integer"
        ),
    ),
}
