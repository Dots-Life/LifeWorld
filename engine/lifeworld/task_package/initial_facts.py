"""Bind immutable subject facts to explicitly selected provider instances."""

from lifeworld.apps.package_schema import AppPackageError
from lifeworld.plugins.initialization import (
    fact_definitions,
    sourced_fact,
    validate_initial_facts,
)
from .input_contract import validate_initial_fact_selection


def provider_facts(definitions, *, package_id, content_digest, instance_id, owner):
    source = {
        **(owner or {"kind": "package", "ref": instance_id}),
        "package_id": package_id,
        "content_digest": content_digest,
        "instance_id": instance_id,
    }
    return [
        sourced_fact(source, key, definition)
        for key, definition in fact_definitions(definitions).items()
    ]


def bind_initial_facts(
    selection, packages, descriptors, *, organizations=(), ownership=None
):
    validate_initial_fact_selection(selection)
    sources = {}
    for package in packages:
        subject = package.component("persona", required=True)["persona_id"]
        previous = sources.get(("person", subject))
        if previous and previous[0].content_digest != package.content_digest:
            raise AppPackageError("Initial facts disagree across roles of " + subject)
        sources[("person", subject)] = (
            package,
            package.component("initial_facts") or {},
            "",
        )
    for package in organizations:
        instance = getattr(package, "instance_id", "") or package.package_id
        for subject, definitions in (package.component("initial_facts") or {}).items():
            if subject not in (ownership or {}).get(instance, set()):
                raise AppPackageError(
                    "Initial fact source is outside the package's owned organizations: "
                    + subject
                )
            key = ("organization", subject)
            if key in sources:
                raise AppPackageError(
                    "Duplicate organization initial fact source: " + subject
                )
            sources[key] = (package, fact_definitions(definitions), instance)
    providers = {row["instance_id"]: row for row in descriptors}
    for row in selection:
        source = row["source"]
        selected = sources.get((source["kind"], source["ref"]))
        provider = providers.get(row["provider"])
        if selected is None or provider is None:
            raise AppPackageError(
                "Initial fact selection names an uninstalled source or provider"
            )
        package, definitions, instance = selected
        if row["fact"] not in definitions:
            raise AppPackageError("Selected initial fact is unavailable")
        fact = sourced_fact(
            {
                **source,
                "package_id": package.package_id,
                "content_digest": package.content_digest,
                "instance_id": instance,
            },
            row["fact"],
            fact_definitions(definitions)[row["fact"]],
        )
        provider["initial_facts"].append(fact)
    for provider in descriptors:
        try:
            validate_initial_facts(
                provider["initialization_contracts"], provider["initial_facts"]
            )
        except ValueError as exc:
            raise AppPackageError(f"{provider['instance_id']}: {exc}") from exc
