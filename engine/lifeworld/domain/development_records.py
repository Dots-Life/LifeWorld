"""Personal progress projections expose observed records, never latent values."""

from ..core.business_truth import (
    BusinessLifecycle,
    BusinessProjection,
    BusinessRecordContract,
    BusinessStateEffect,
    STATELESS_LIFECYCLE,
    event_trigger,
    scalar_field,
)


def declared(kind, identity, fields, lifecycle):
    fields = {**fields, identity: "identifier"}
    return BusinessRecordContract(
        "development." + kind,
        identity,
        tuple(
            scalar_field(key, "scalar." + value)
            for key, value in sorted(fields.items())
        ),
        lifecycle,
        tuple(
            sorted(
                (
                    BusinessProjection(
                        "development." + kind + ".read", kind, tuple(sorted(fields))
                    ),
                    *(
                        (
                            BusinessProjection(
                                "development.assessment.list",
                                "assessments[]",
                                tuple(sorted(fields)),
                            ),
                        )
                        if kind == "assessment"
                        else ()
                    ),
                ),
                key=lambda row: row.query,
            )
        ),
    )


ACTIVITY = declared(
    "activity",
    "activity_id",
    dict(subject_ref="identifier", kind="text", status="state"),
    BusinessLifecycle(
        "status",
        ("cancelled", "completed", "in_progress"),
        ("in_progress",),
        ("cancelled", "completed"),
        (
            BusinessStateEffect(
                event_trigger("DevelopmentActivityStarted"), "", "in_progress", False
            ),
            BusinessStateEffect(
                event_trigger("DevelopmentActivityFinished"),
                "in_progress",
                "cancelled",
                False,
            ),
            BusinessStateEffect(
                event_trigger("DevelopmentActivityFinished"),
                "in_progress",
                "completed",
                False,
            ),
        ),
    ),
)
MEASUREMENT = declared(
    "measurement",
    "measurement_id",
    dict(
        model_id="identifier",
        subject_ref="identifier",
        issuer_ref="identifier",
        value="number",
        unit="text",
        taken_at_sec="integer",
    ),
    STATELESS_LIFECYCLE,
)
ASSESSMENT = declared(
    "assessment",
    "assessment_id",
    dict(
        measurement_id="identifier",
        model_id="identifier",
        subject_ref="identifier",
        issuer_ref="identifier",
        score="number",
        unit="text",
        passed="boolean",
        status="state",
    ),
    BusinessLifecycle(
        "status",
        ("prepared", "published", "revoked"),
        ("prepared",),
        ("revoked",),
        (
            BusinessStateEffect(
                event_trigger("DevelopmentAssessmentPrepared"), "", "prepared", False
            ),
            BusinessStateEffect(
                event_trigger("DevelopmentAssessmentPublished"),
                "prepared",
                "published",
                False,
            ),
            BusinessStateEffect(
                event_trigger("DevelopmentAssessmentRevoked"),
                "published",
                "revoked",
                False,
            ),
        ),
    ),
)
