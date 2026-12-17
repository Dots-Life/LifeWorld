"""Public work-order fields; execution bookkeeping stays inside the engine."""

TEXT_FIELDS = (
    "job_id", "business_ref", "organization_ref", "operator_ref", "worker_id",
    "asset_id", "service_type", "service_group", "place_id", "asset_right",
    "owner_ref", "status", "delay_reason", "actual_started_at", "actual_completed_at",
)
TIME_FIELDS = ("start_sec", "end_sec", "expected_start_sec")
WORK_VIEW = {
    "type": "object",
    "properties": {
        **{name: {"type": "string"} for name in TEXT_FIELDS},
        **{name: {"type": "integer"} for name in TIME_FIELDS},
    },
    "required": [*TEXT_FIELDS, *TIME_FIELDS],
    "additionalProperties": False,
}


def public_work(job):
    return {
        **{name: job.get(name, "") for name in TEXT_FIELDS},
        **{name: job.get(name, 0) for name in TIME_FIELDS},
    }
