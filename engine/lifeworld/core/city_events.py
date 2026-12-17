"""Additional city-owner event declarations, merged into the canonical registry."""

from .operational_contracts import interruption_events
from .development_contracts import DEVELOPMENT_EVENTS
from .journey_contracts import JOURNEY_EVENTS

CITY_EVENTS = {
    "WorkforceAvailabilityChanged": (
        "workforce",
        dict(area="string", source_event_ref="string"),
    ),
    "ServiceWorkScheduled": (
        "service_execution",
        dict(
            job_id="string",
            business_ref="string",
            organization_ref="string",
            operator_ref="string",
            user="string",
            worker_id="string",
            asset_id="string",
            asset_right="string",
            service_type="string",
            service_group="string",
            place_id="string",
            start_sec="integer",
            end_sec="integer",
            schedule_revision="integer",
        ),
    ),
    "ServiceWorkCancelled": (
        "service_execution",
        dict(
            job_id="string",
            business_ref="string",
            organization_ref="string",
            operator_ref="string",
            user="string",
        ),
    ),
    "ServiceWorkRescheduled": (
        "service_execution",
        dict(
            job_id="string",
            business_ref="string",
            organization_ref="string",
            operator_ref="string",
            user="string",
            start_sec="integer",
            end_sec="integer",
            schedule_revision="integer",
        ),
    ),
    "ServiceVisitSuspended": (
        "service_execution",
        dict(
            job_id="string",
            organization_ref="string",
            user="string",
            business_ref="string",
            remaining_work_sec="integer",
            blocking_refs="array",
            execution_revision="integer",
        ),
    ),
    "ResourceWindowReserved": (
        "resources",
        dict(
            window_id="string",
            resource_id="string",
            holder_ref="string",
            amount="integer",
            start_sec="integer",
            end_sec="integer",
            revision="integer",
        ),
    ),
    "ResourceWindowReleased": (
        "resources",
        dict(window_id="string", revision="integer"),
    ),
    "CapacityRequested": (
        "capacity",
        dict(
            resource_id="string",
            reservation_id="string",
            quantity="integer",
            owner_ref="string",
            principal_ref="string",
        ),
    ),
    "CapacityReleaseRequested": (
        "capacity",
        dict(resource_id="string", reservation_id="string"),
    ),
    "CommitmentAccepted": (
        "commitments",
        {"commitment_id": "string", "actor_ref": "string"},
    ),
    "AssetRightGranted": (
        "assets",
        {
            "grant_id": "string",
            "asset_id": "string",
            "owner_ref": "string",
            "grantee_ref": "string",
            "rights": "array",
            "start_sec": "integer",
            "end_sec": "integer",
            "exclusive": "boolean",
            "revocable": "boolean",
        },
    ),
    "AssetRightHandedOver": (
        "assets",
        {
            "grant_id": "string",
            "asset_id": "string",
            "owner_ref": "string",
            "grantee_ref": "string",
            "at_sec": "integer",
        },
    ),
    "AssetRightRevoked": (
        "assets",
        {
            "grant_id": "string",
            "asset_id": "string",
            "owner_ref": "string",
            "grantee_ref": "string",
            "reason": "string",
            "at_sec": "integer",
        },
    ),
}


CITY_EVENTS.update(interruption_events())


CITY_EVENTS.update(
    {kind: ("development", fields) for kind, fields in DEVELOPMENT_EVENTS.items()}
)

CITY_EVENTS.update(JOURNEY_EVENTS)
CITY_EVENTS["InventoryAvailabilityPublished"] = (
    "inventory",
    dict(entity_id="string", area="string", available="boolean"),
)
CITY_EVENTS.update(
    {
        "NotificationPublished": ("communication", dict(notification="object")),
        **{
            name: (
                "communication",
                dict(
                    notification_id="string",
                    subject_ref="string",
                    issuer_ref="string",
                    at_sec="integer",
                ),
            )
            for name in (
                "NotificationDelivered",
                "NotificationRead",
                "NotificationExpired",
            )
        },
    }
)


# Delivery carries the content actually received, scoped to its recipient.
CITY_EVENTS["NotificationDelivered"][1].update(
    title="string", body="string", kind="string", reference_ref="string"
)


def extend_protocols(protocols, protocol_type):
    from dataclasses import replace

    rows = {row.owner_system: row for row in protocols}
    for name, (owner, _) in CITY_EVENTS.items():
        row = rows.get(owner, protocol_type(owner, produces=(), consumes=()))
        rows[owner] = replace(
            row,
            produces=tuple(sorted((*row.produces, name))),
            consumes=tuple(sorted((*row.consumes, name))),
        )
    row = rows["inventory"]
    rows["inventory"] = replace(
        row,
        consumes=tuple(
            name for name in row.consumes if name != "InventoryAvailabilityPublished"
        ),
    )
    for owner in ("fulfillment",):
        row = rows[owner]
        rows[owner] = replace(
            row,
            produces=tuple(
                sorted(
                    (set(row.produces) - {"CapacityReserved", "CapacityReleased"})
                    | {"CapacityRequested", "CapacityReleaseRequested"}
                )
            ),
            consumes=tuple(
                sorted(
                    set(row.consumes)
                    | {"CapacityReserved"}
                    | ({"CapacityRequested"} if owner == "fulfillment" else set())
                )
            ),
        )
    for owner in ("capacity",):
        row = rows[owner]
        rows[owner] = replace(
            row,
            produces=tuple(
                sorted(set(row.produces) | {"ResourceDefined", "ResourceAccountOpened"})
            ),
        )
    row = rows["development"]
    rows["development"] = replace(
        row,
        produces=tuple(
            sorted(
                set(row.produces)
                | {
                    "ResourceDefined",
                    "ResourceAccountOpened",
                    "ResourceHeld",
                    "ResourceHoldReleased",
                }
            )
        ),
    )
    row = rows["capacity"]
    rows["capacity"] = replace(
        row,
        consumes=tuple(
            sorted(
                set(row.consumes) | {"ResourceWindowReserved", "ResourceWindowReleased"}
            )
        ),
    )
    row = rows["service_execution"]
    rows["service_execution"] = replace(
        row,
        consumes=tuple(
            sorted(
                set(row.consumes)
                | set(interruption_events())
                | {
                    "AssetRightGranted",
                    "AssetRightHandedOver",
                    "AssetRightRevoked",
                    "WorkforceAvailabilityChanged",
                }
            )
        ),
    )
    for owner, produces, consumes in (
        (
            "transit",
            {
                "ResourceDefined",
                "ResourceAccountOpened",
                "ResourceHeld",
                "ResourceHoldReleased",
                "CapacityReserved",
                "CapacityReleased",
            },
            set(),
        ),
        (
            "mobility",
            {
                "ResourceDefined",
                "ResourceAccountOpened",
                "ResourceHeld",
                "ResourceHoldReleased",
                "SpatialTravelStarted",
                "SpatialEntityLocated",
                "SpatialPositionUnconfirmed",
                "TransitTicketChanged",
            },
            {
                "TransitTripDeparted",
                "TransitTripArrived",
                "TransitTripCancelled",
                "TransitTicketChanged",
            },
        ),
    ):
        row = rows[owner]
        rows[owner] = replace(
            row,
            produces=tuple(sorted(set(row.produces) | produces)),
            consumes=tuple(sorted(set(row.consumes) | consumes)),
        )
    return tuple(rows[key] for key in sorted(rows))
