"""Author-owned absolute business deadline, carried only over private channels."""

from datetime import datetime, timezone
import re


def deadline_ns(value: str | None) -> int | None:
    if value is None:
        return None
    if type(value) is not str or not re.fullmatch(
        r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:Z|[+-]\d{2}:\d{2})", value
    ):
        raise ValueError(
            "world_deadline_at requires an absolute ISO timestamp with timezone and whole seconds"
        )
    try:
        instant = datetime.fromisoformat(value)
    except ValueError as exc:
        raise ValueError("invalid world_deadline_at") from exc
    delta = instant.astimezone(timezone.utc) - datetime(1970, 1, 1, tzinfo=timezone.utc)
    return (delta.days * 86400 + delta.seconds) * 1_000_000_000
