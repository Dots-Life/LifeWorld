"""Owner-declared business signals available to trusted content packages.

This is distinct from resident observations and from canonical reducer wiring.
No export means packages cannot subscribe, even when a raw event exists.
"""

from dataclasses import dataclass, replace


@dataclass(frozen=True)
class PackageEventDelivery:
    fields: tuple[str, ...]
    organization_field: str = ""
    app_field: str = ""
    subject_field: str = ""
    public: bool = False

    def validate(self, contract):
        from ..kernel.projection_safety import projection_path_is_engine_internal
        from .event_contracts import EventContractError

        schema = contract.payload_schema
        if (
            type(self.fields) is not tuple
            or not self.fields
            or len(set(self.fields)) != len(self.fields)
            or any(
                type(field) is not str
                or field not in schema.properties
                or projection_path_is_engine_internal(field)
                or (field == "metadata")
                for field in self.fields
            )
        ):
            raise EventContractError(
                "package delivery must name explicit business payload fields"
            )
        if type(self.public) is not bool or (
            self.public and (not contract.audience.public)
        ):
            raise EventContractError(
                "public package delivery requires a public event audience"
            )
        for field in (self.organization_field, self.app_field, self.subject_field):
            if type(field) is not str or (
                field
                and (
                    field not in schema.required
                    or schema.properties.get(field) != ("string",)
                )
            ):
                raise EventContractError(
                    "package routing requires a mandatory string payload field"
                )
        if not (
            self.public
            or self.organization_field
            or self.app_field
            or self.subject_field
        ):
            raise EventContractError(
                "package delivery requires an explicit audience scope"
            )


def install_builtin_package_deliveries(registry):
    exports = {
        "FulfillmentStatusChanged": PackageEventDelivery(
            ("order_id", "business_ref", "user", "merchant_ref", "status", "at_sec"),
            organization_field="merchant_ref",
            subject_field="user",
        ),
        "WeatherChanged": PackageEventDelivery(
            ("area", "condition", "temp_c"), public=True
        ),
        "EnvironmentConditionChanged": PackageEventDelivery(
            ("area", "condition", "previous", "temperature_c", "aqi", "pm25", "season"),
            public=True,
        ),
        "TrafficChanged": PackageEventDelivery(
            ("area", "congestion", "cause"), public=True
        ),
        "CapacityReserved": PackageEventDelivery(
            ("resource_id", "reservation_id", "quantity", "owner_ref"),
            organization_field="owner_ref",
        ),
        "ServiceVisitStarted": PackageEventDelivery(
            ("job_id", "business_ref", "organization_ref", "user"),
            organization_field="organization_ref",
            subject_field="user",
        ),
        "ServiceVisitCompleted": PackageEventDelivery(
            ("job_id", "business_ref", "organization_ref", "user"),
            organization_field="organization_ref",
            subject_field="user",
        ),
        "ServiceVisitDelayed": PackageEventDelivery(
            (
                "job_id",
                "business_ref",
                "organization_ref",
                "user",
                "delay_minutes",
                "reason",
                "expected_start_sec",
            ),
            organization_field="organization_ref",
            subject_field="user",
        ),
        "AsyncActionResolved": PackageEventDelivery(
            ("ref", "app_id", "description", "result", "user"),
            app_field="app_id",
            subject_field="user",
        ),
    }
    from .city_events import CITY_EVENTS

    for name in ("AssetRightGranted", "AssetRightHandedOver", "AssetRightRevoked"):
        exports[name] = PackageEventDelivery(
            tuple(CITY_EVENTS[name][1]),
            organization_field="owner_ref",
            subject_field="grantee_ref",
        )
    from .operational_contracts import interruption_events

    for name, (_, fields) in interruption_events().items():
        exports[name] = PackageEventDelivery(
            tuple(fields), organization_field="owner_ref"
        )
    for name in (
        "ServiceWorkScheduled",
        "ServiceWorkCancelled",
        "ServiceWorkRescheduled",
    ):
        exports[name] = PackageEventDelivery(
            tuple(CITY_EVENTS[name][1]),
            organization_field="operator_ref",
            subject_field="user",
        )
    exports["ServiceVisitSuspended"] = PackageEventDelivery(
        tuple(CITY_EVENTS["ServiceVisitSuspended"][1]),
        organization_field="organization_ref",
        subject_field="user",
    )
    for name in ("DevelopmentAssessmentPublished", "DevelopmentAssessmentRevoked"):
        exports[name] = PackageEventDelivery(
            tuple(CITY_EVENTS[name][1]),
            organization_field="issuer_ref",
            subject_field="subject_ref",
        )
    for name in (
        "TransitTripForecastChanged",
        "TransitTripDeparted",
        "TransitTripArrived",
        "TransitTripCancelled",
    ):
        exports[name] = PackageEventDelivery(
            tuple(CITY_EVENTS[name][1]), organization_field="operator_ref"
        )
    exports["TransitTicketChanged"] = PackageEventDelivery(
        tuple(CITY_EVENTS["TransitTicketChanged"][1]),
        organization_field="operator_ref",
        subject_field="subject_ref",
    )
    for name in ("ItineraryStarted", "ItineraryLegChanged", "ItineraryEnded"):
        exports[name] = PackageEventDelivery(
            tuple(CITY_EVENTS[name][1]), subject_field="subject_ref"
        )
    for name in ("NotificationDelivered", "NotificationRead", "NotificationExpired"):
        exports[name] = PackageEventDelivery(
            tuple(CITY_EVENTS[name][1]),
            organization_field="issuer_ref",
            subject_field="subject_ref",
        )
    exports["InventoryAvailabilityPublished"] = PackageEventDelivery(
        ("entity_id", "area", "available"), public=True
    )
    exports["WorkAssigned"] = PackageEventDelivery(
        ("assignment_id", "task_ref", "organization_ref", "user", "worker_id"),
        organization_field="organization_ref",
        subject_field="user",
    )
    additions = {
        "CapacityReserved": {"owner_ref": ("string",), "principal_ref": ("string",)},
        "ServiceVisitDelayed": {
            "reason": ("string",),
            "expected_start_sec": ("integer",),
        },
    }
    for name, delivery in exports.items():
        contract = registry.require(name)
        schema = contract.payload_schema
        route_fields = tuple(
            field
            for field in (
                delivery.organization_field,
                delivery.app_field,
                delivery.subject_field,
            )
            if field
        )
        properties = {**schema.properties, **additions.get(name, {})}
        for field in route_fields:
            properties[field] = ("string",)
        registry.register(
            replace(
                contract,
                payload_schema=replace(
                    schema,
                    required=tuple(dict.fromkeys((*schema.required, *route_fields))),
                    properties=properties,
                    nonempty=tuple(dict.fromkeys((*schema.nonempty, *route_fields))),
                ),
                package_delivery=delivery,
                audience=replace(
                    contract.audience, classification="public", public=True
                )
                if name == "InventoryAvailabilityPublished"
                else contract.audience,
                projectable=True
                if name == "InventoryAvailabilityPublished"
                else contract.projectable,
            ),
            replace_existing=True,
        )
