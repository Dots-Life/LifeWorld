"""Personal progress facts distinguish latent state, measured evidence and release."""

DEVELOPMENT_EVENTS = {
    "DevelopmentModelDefined": dict(model="object"),
    "DevelopmentProfileEnrolled": dict(profile="object"),
    "DevelopmentActivityStarted": dict(
        activity="object", rng_subject="string", rng_state="array"
    ),
    "DevelopmentActivityFinished": dict(
        activity_id="string",
        subject_ref="string",
        status="string",
        at_sec="integer",
        updates="array",
        rng_subject="string",
        rng_state="array",
    ),
    "DevelopmentMeasurementTaken": dict(
        measurement="object", profile="object", rng_subject="string", rng_state="array"
    ),
    "DevelopmentAssessmentPrepared": dict(assessment="object"),
    "DevelopmentAssessmentPublished": dict(
        assessment_id="string",
        subject_ref="string",
        issuer_ref="string",
        at_sec="integer",
    ),
    "DevelopmentAssessmentRevoked": dict(
        assessment_id="string",
        subject_ref="string",
        issuer_ref="string",
        reason="string",
        at_sec="integer",
    ),
}
