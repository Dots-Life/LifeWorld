"""Owned component failures, distinct from rejected business and Kernel defects."""

from copy import deepcopy


class ComponentUnavailable(RuntimeError):
    def __init__(self, instance_id, incident_id):
        self.instance_id, self.incident_id = instance_id, incident_id
        self.code = "service_unavailable"
        super().__init__(
            f"Service is unavailable: {instance_id}; incident={incident_id}"
        )

    def result(self):
        return dict(
            message=str(self),
            failure_kind="component_fault",
            instance_id=self.instance_id,
            incident_id=self.incident_id,
        )


def active_incidents(world):
    """Small persistence cut, including faults recovered since the last save."""
    values = {
        ("app", identity): (
            getattr(app, "_failure", None),
            getattr(app, "_failure_history", []),
        )
        for identity, app in world.apps.items()
    }
    if world.ctx.has_system("plugins"):
        values.update(
            {
                ("service", identity): (service.failure, service.failure_history)
                for identity, service in world.ctx.get_system(
                    "plugins"
                ).instances.items()
            }
        )
    result = {
        key: (failure["incident_id"] if failure is not None else None, len(history))
        for key, (failure, history) in values.items()
        if history
    }
    result.update(world.renderer_failures.signature())
    return result


def saved_incidents(snapshot):
    values = {
        ("app", identity): (row.get("failure"), row.get("failure_history", []))
        for identity, row in snapshot["apps"].items()
    }
    values.update(
        {
            ("service", identity): (row["failure"], row["failure_history"])
            for identity, row in snapshot["systems"].get("plugins", {}).items()
        }
    )
    values.update(
        {
            ("renderer", identity): (row["failure"], row["failure_history"])
            for identity, row in snapshot["renderer_failures"].items()
        }
    )
    return {
        key: (failure["incident_id"] if failure is not None else None, len(history))
        for key, (failure, history) in values.items()
        if history
    }


def validate_history(history, active, *, identity_field, identity):
    if type(history) is not list:
        raise ValueError("Component failure history must be a list")
    seen, unresolved = set(), []
    for entry in history:
        if type(entry) is not dict or set(entry) != {"incident", "recovered_at_sec"}:
            raise ValueError("Invalid component incident history entry")
        failure = entry["incident"]
        if (
            type(failure) is not dict
            or failure.get(identity_field) != identity
            or type(failure.get("message")) is not str
            or any(
                type(failure.get(key)) is not str or not failure[key]
                for key in ("incident_id", "code")
            )
        ):
            raise ValueError("Invalid component incident identity")
        at = failure.get("world_time_sec")
        if type(at) is not int or at < 0 or failure["incident_id"] in seen:
            raise ValueError("Invalid or duplicate component incident")
        seen.add(failure["incident_id"])
        recovered = entry["recovered_at_sec"]
        if recovered is None:
            unresolved.append(failure)
        elif type(recovered) is not int or recovered < at:
            raise ValueError("Invalid component recovery time")
    if unresolved != ([] if active is None else [active]) or (
        unresolved and history[-1]["incident"] != active
    ):
        raise ValueError("Active component failure differs from its history")


def component_health(world):
    """Control-plane diagnostics; recovery never erases a trial's failures."""
    entries = [
        ("app", identity, getattr(app, "_failure_history", []))
        for identity, app in world.apps.items()
    ]
    entries.extend(
        ("renderer", identity, history)
        for identity, history in world.renderer_failures.histories()
    )
    if world.ctx.has_system("plugins"):
        entries.extend(
            ("service", identity, service.failure_history)
            for identity, service in world.get_system("plugins").instances.items()
        )
    failures = []
    for kind, identity, history in entries:
        for entry in history:
            failure = entry["incident"]
            failures.append(
                {
                    "kind": kind,
                    "instance_id": identity,
                    **{
                        key: failure[key]
                        for key in ("incident_id", "code", "message", "world_time_sec")
                    },
                    "recovered_at_sec": entry["recovered_at_sec"],
                }
            )
    failures.sort(
        key=lambda row: (
            row["world_time_sec"],
            row["kind"],
            row["instance_id"],
            row["incident_id"],
        )
    )
    return {
        "failure_count": len(failures),
        "active_count": sum(row["recovered_at_sec"] is None for row in failures),
        "failures": deepcopy(failures),
    }
