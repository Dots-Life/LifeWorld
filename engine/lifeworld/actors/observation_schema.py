"""Pure contracts for declared Actor observations; safe for author tooling."""


def _exact(value):
    return (
        type(value) is str
        and bool(value)
        and value == value.strip()
        and not any(char in value for char in "*?[]")
    )


def validate_observation_declarations(rows):
    """One declaration contract for Task compilation and Actor registration."""
    if type(rows) is not list or len(rows) > 32:
        raise ValueError("package_observations requires at most 32 declarations")
    seen = set()
    for row in rows:
        if (
            type(row) is not dict
            or set(row) != {"id", "instance_id", "view", "payload"}
            or any(not _exact(row[key]) for key in ("id", "instance_id", "view"))
            or (row["payload"] is not None and type(row["payload"]) is not dict)
            or row["id"] in seen
        ):
            raise ValueError(
                "package_observations requires unique id, exact instance/view and "
                "a prefetch payload or null for an on-demand query"
            )
        seen.add(row["id"])
    return rows
