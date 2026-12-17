"""Canonical operational cause identities and event field declarations."""

# owner -> command prefix, event prefix, entity collection, controlling principal
INTERRUPTION_OWNERS = {
    "assets": ("asset", "Asset", "assets", "owner_ref"),
    "workforce": ("workforce", "Worker", "workers", "organization_ref"),
    "organizations": (
        "organization",
        "Organization",
        "organizations",
        "organization_id",
    ),
}


def interruption_events():
    fields = dict(
        entity_id="string",
        owner_ref="string",
        root_cause_id="string",
        revision="integer",
    )
    return {
        f"{prefix}Interruption{suffix}": (owner, {**fields, **extra})
        for owner, (_, prefix, _, _) in INTERRUPTION_OWNERS.items()
        for suffix, extra in (
            (
                "Declared",
                dict(start_sec="integer", end_sec=("integer", "null"), reason="string"),
            ),
            ("Cleared", dict(at_sec="integer")),
            ("Boundary", dict(phase="string", at_sec="integer")),
        )
    }
