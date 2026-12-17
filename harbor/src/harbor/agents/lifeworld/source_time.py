"""World timestamps captured at native source boundaries, never reconstructed."""

from datetime import UTC, datetime

from harbor.models.trial.outcome import EvaluatorFaultError


def time_error(message):
    return EvaluatorFaultError(
        message, code="native_world_time_invalid", phase="agent_observation_collection"
    )


def world_iso(value):
    if type(value) is not int or value < 0:
        raise time_error("native lifecycle has no authorized World timestamp")
    seconds, nanoseconds = divmod(value, 1_000_000_000)
    # Integer arithmetic avoids rounding .999999999 into the next World second.
    base = datetime.fromtimestamp(seconds, UTC).strftime("%Y-%m-%dT%H:%M:%S")
    return f"{base}.{nanoseconds:09d}+00:00"


def source_timing(value):
    if not isinstance(value, dict) or set(value) != {
        "line",
        "world_time",
        "host_observed_at",
        "source_id",
    }:
        raise time_error(
            "native timing record must contain its World/source identity and separate host timestamp"
        )
    if (
        type(value["line"]) is not int
        or value["line"] < 1
        or not isinstance(value["source_id"], str)
        or not value["source_id"]
    ):
        raise time_error("native timing record has invalid source identity")
    for name in ("world_time", "host_observed_at"):
        try:
            parsed = datetime.fromisoformat(value[name])
        except (TypeError, ValueError) as error:
            raise time_error("native timing record has invalid " + name) from error
        if parsed.tzinfo is None:
            raise time_error("native timing record requires timezone-aware " + name)
    return dict(value)
