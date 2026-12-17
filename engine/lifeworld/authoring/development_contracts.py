"""Content defines bounded models; resident interfaces never read latent state."""

from .schema import object_schema as obj, array_schema as arr, nullable

S = {"type": "string"}
ID = {"type": "string", "minLength": 1}
N = {"type": "number"}
POS = {"type": "number", "minimum": 0}
TIME = {"type": "integer", "minimum": 0}
B = {"type": "boolean"}
META = obj({}, extra=True)
ACTIVITY = dict(
    kind=ID,
    gain_per_hour=N,
    variability={"type": "number", "minimum": 0, "maximum": 1},
    min_duration_sec={"type": "integer", "minimum": 1, "maximum": 86400},
    max_duration_sec={"type": "integer", "minimum": 1, "maximum": 86400},
)
MODEL = dict(
    model_id=ID,
    owner_ref=ID,
    name=ID,
    unit=ID,
    minimum=N,
    maximum=N,
    baseline=N,
    decay_per_day=POS,
    measurement_error=POS,
    measurement_bias=N,
    self_measurement=B,
    pass_threshold=N,
    higher_is_better=B,
    evidence_valid_sec={"type": "integer", "minimum": 1},
    activities=arr(obj(ACTIVITY, ACTIVITY), maximum=16),
)
MEASUREMENT = dict(
    measurement_id=ID,
    model_id=ID,
    subject_ref=ID,
    issuer_ref=ID,
    value=N,
    unit=ID,
    taken_at_sec=TIME,
    profile_revision={"type": "integer", "minimum": 1},
)
ASSESSMENT = dict(
    assessment_id=ID,
    measurement_id=ID,
    model_id=ID,
    subject_ref=ID,
    issuer_ref=ID,
    score=N,
    unit=ID,
    passed=B,
    status=ID,
    prepared_at_sec=TIME,
    published_at_sec=nullable(TIME),
    valid_until_sec=TIME,
    history=arr(META),
)
RESOURCE_INPUTS = {
    "development.model.define": (("model_id", "development-model:"),),
    "development.model.read": (("model_id", "development-model:"),),
    "development.profile.enroll": (("model_id", "development-model:"),),
    **{
        f"development.activity.{action}": (("activity_id", "activity:"),)
        for action in ("start", "cancel", "read")
    },
    "development.measure": (
        ("model_id", "development-model:"),
        ("subject_ref", "identity:"),
    ),
    "development.measurement.read": (("measurement_id", "measurement:"),),
    **{
        f"development.assessment.{action}": (("assessment_id", "assessment:"),)
        for action in ("prepare", "publish", "revoke", "read")
    },
}


def extend_development_contracts(add):
    errors = (
        "invalid_development",
        "development_forbidden",
        "development_not_found",
        "development_exists",
        "development_state",
        "development_consent_required",
        "resource_insufficient",
    )

    def command(name, inputs, outputs):
        add(
            name,
            "command",
            "development",
            "按内容声明模型记录投入、测量或评估；不直接写任务成功。",
            obj(inputs, inputs),
            obj(outputs, outputs),
            errors,
        )

    add(
        "development.assessment.list",
        "query",
        "development",
        "列出本人已发布评估或本机构签发的评估，不产生事实。",
        obj({}),
        obj({"assessments": arr(obj(ASSESSMENT, ASSESSMENT))}, ("assessments",)),
    )
    command("development.model.define", MODEL, dict(model_id=ID))
    command(
        "development.profile.enroll",
        dict(model_id=ID),
        dict(model_id=ID, subject_ref=ID),
    )
    command(
        "development.activity.start",
        dict(
            activity_id=ID,
            model_ids=arr(ID, maximum=16),
            kind=ID,
            duration_sec={"type": "integer", "minimum": 1, "maximum": 86400},
        ),
        dict(activity_id=ID, status=ID),
    )
    command(
        "development.activity.cancel",
        dict(activity_id=ID),
        dict(activity_id=ID, status=ID),
    )
    command(
        "development.measure",
        dict(measurement_id=ID, model_id=ID, subject_ref=ID),
        dict(measurement_id=ID),
    )
    command(
        "development.assessment.prepare",
        dict(assessment_id=ID, measurement_id=ID),
        dict(assessment_id=ID, status=ID),
    )
    command(
        "development.assessment.publish",
        dict(assessment_id=ID),
        dict(assessment_id=ID, status=ID),
    )
    command(
        "development.assessment.revoke",
        dict(assessment_id=ID, reason=ID),
        dict(assessment_id=ID, status=ID),
    )
    for kind, identity, row in (
        ("model", "model_id", MODEL),
        ("measurement", "measurement_id", MEASUREMENT),
        ("assessment", "assessment_id", ASSESSMENT),
    ):
        add(
            f"development.{kind}.read",
            "query",
            "development",
            "读取已授权的模型说明、测量记录或已发布评估。",
            obj({identity: ID}, (identity,)),
            obj({kind: nullable(obj(row, row))}, (kind,)),
        )
    add(
        "development.activity.read",
        "query",
        "development",
        "读取本人真实活动时间和状态，不暴露潜在数值。",
        obj(dict(activity_id=ID), ("activity_id",)),
        obj(dict(activity=nullable(META)), ("activity",)),
    )
