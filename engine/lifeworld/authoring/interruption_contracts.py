"""Package-controlled business interruptions, with an explicit affected owner."""

from ..core.operational_contracts import INTERRUPTION_OWNERS
from .schema import object_schema as obj, nullable

ID = {"type": "string", "minLength": 1}
TIME = {"type": "integer", "minimum": 0}
RESOURCE_INPUTS = {
    f"{prefix}.interruption.{action}": (("entity_id", f"{prefix}:"),)
    for prefix, _, _, _ in INTERRUPTION_OWNERS.values()
    for action in ("declare", "clear")
}


def extend_interruption_contracts(add):
    errors = (
        "invalid_interruption",
        "interruption_entity_unknown",
        "interruption_forbidden",
        "interruption_not_found",
    )
    output = dict(
        entity_id=ID,
        root_cause_id=ID,
        revision={"type": "integer", "minimum": 1},
        status={"type": "string", "enum": ["declared", "cleared"]},
    )
    for owner, (prefix, _, _, _) in INTERRUPTION_OWNERS.items():
        base = dict(entity_id=ID, root_cause_id=ID)
        for action, fields in (
            (
                "declare",
                {**base, "start_sec": TIME, "end_sec": nullable(TIME), "reason": ID},
            ),
            ("clear", base),
        ):
            add(
                f"{prefix}.interruption.{action}",
                "command",
                owner,
                "记录或清除一个独立运营阻断原因；不影响其他根因，不推断政策或价格。",
                obj(fields, fields),
                obj(output, output),
                errors,
            )
