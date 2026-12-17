"""Check Task-selected Actor interfaces against exact installed publications.

This checks declared knowledge access, not the semantic sufficiency of a role's
knowledge. It imports no package implementation and grants no new authority.
"""

from copy import deepcopy

from ..actors.observation_schema import validate_observation_declarations
from ..apps.package_schema import AppPackageError
from ..authoring.expressions import check_binding
from ..authoring.schema import object_schema, validate_value
from ..plugins.service_contracts import service_contracts


def actor_interface_report(actors, plugins):
    installed = {row["instance_id"]: row for row in plugins}
    if len(installed) != len(plugins):
        raise AppPackageError("Actor interfaces require unique installed instances")
    try:
        publications = {
            key: service_contracts(row["service_exports"])
            for key, row in installed.items()
        }
    except ValueError as exc:
        raise AppPackageError(str(exc)) from exc
    principal = actors["principal"]
    bindings = [
        (
            principal["actor_id"],
            "principal.llm",
            principal["scenario"],
            principal["scenario"]["package_observations"],
        )
    ]
    bindings.extend(
        (
            row["actor_id"],
            "actor.llm-service",
            row["policy"]["scenario"],
            row["attributes"].get("package_observations", []),
        )
        for row in actors["members"]
        if row["policy"]["type"] == "llm_service"
    )
    report = []
    for actor, policy, scenario, observations in bindings:
        interfaces = []

        def require(instance, operation, kind):
            label = f"Actor {actor}: {instance}/{operation}"
            if instance not in installed:
                raise AppPackageError(label + ": package instance is not installed")
            package = installed[instance]
            contract = publications[instance].get(operation)
            if contract is None or contract["kind"] != kind:
                raise AppPackageError(label + f": missing published {kind} contract")
            field = "views" if kind == "query" else "commands"
            if not any(
                grant["actor_id"] == actor
                and grant["policy_id"] == policy
                and operation in grant[field]
                for grant in package["binding"].get("actor_grants", [])
            ):
                raise AppPackageError(
                    label + ": publisher has not granted this identity/policy"
                )
            interfaces.append(
                dict(instance_id=instance, operation=operation, **deepcopy(contract))
            )
            return contract, label

        try:
            for query in validate_observation_declarations(observations):
                contract, label = require(query["instance_id"], query["view"], "query")
                if query["payload"] is not None:
                    validate_value(
                        query["payload"], contract["input_schema"], path=label
                    )
                interfaces[-1]["prefetch"] = query["payload"] is not None
            for action in scenario["business_actions"]:
                if not action.get("instance_id"):
                    continue
                contract, label = require(
                    action["instance_id"], action["capability"], "command"
                )
                check_binding(
                    action["payload"],
                    contract["input_schema"],
                    {
                        "input": action["input_schema"],
                        "actor": object_schema(
                            {
                                "id": {"type": "string"},
                                "organization_ref": {"type": "string"},
                            },
                            ["id", "organization_ref"],
                        ),
                    },
                    path=label,
                )
        except ValueError as exc:
            raise AppPackageError(str(exc)) from exc
        report.append(dict(actor_id=actor, policy_id=policy, interfaces=interfaces))
    return report
