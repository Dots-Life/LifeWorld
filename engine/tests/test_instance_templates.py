import json

import pytest

from lifeworld.apps.package_schema import AppPackageError
from lifeworld.composition.templates import expand_instances
from lifeworld.core.events import ENGINE_VERSION


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value))


@pytest.fixture
def registry(tmp_path, monkeypatch):
    root = tmp_path / "registry"
    package = root / "organization/workshop/0.1.0"
    write(
        package / "worldengine.json",
        dict(
            schema_id="lifeworld.python-package",
            engine_version=ENGINE_VERSION,
            package_id="workshop",
            release_id="workshop-v0.1.0",
            display_name="工作坊",
            version="0.1.0",
            kind="organization",
            organization="package.json",
            templates="templates.json",
        ),
    )
    (package / "pyproject.toml").write_text(
        '[project]\nname="workshop"\nversion="0.1.0"\n'
    )
    write(
        package / "package.json",
        dict(
            schema_id="lifeworld.organization-package",
            engine_version=ENGINE_VERSION,
            package_id="workshop",
            version="0.1.0",
            description="门店模板",
            world_overlay="world-overlay.json",
            actor_roles=[],
                        app_dependencies=[],
            organization_dependencies=[],
        ),
    )
    write(
        package / "world-overlay.json",
        dict(
            engine_version=ENGINE_VERSION,
            schema_id="lifeworld.world-overlay",
            overlay_id="organization:workshop@0.1.0",
            scope="organization",
            default_provenance=dict(
                source_id="test", data_mode="synthetic", confidence=1.0
            ),
            operations=[],
        ),
    )
    params = dict(
        type="object",
        properties={
            "name": {"type": "string"},
            "capacity": {"type": "integer", "minimum": 1},
        },
        required=["name", "capacity"],
        additionalProperties=False,
    )
    write(
        package / "templates.json",
        dict(
            schema_id="lifeworld.instance-templates",
            engine_version=ENGINE_VERSION,
            templates={
                "standard": {
                    "parameters": params,
                    "defaults": {"capacity": 3},
                    "body": {
                        "records": {
                            "organizations": {
                                "branch": {
                                    "organization_id": {"$local": "organization"},
                                    "name": {"$param": "name"},
                                    "kind": "service",
                                }
                            }
                        },
                        "exports": {
                            "organization": {
                                "kind": "organization",
                                "value": {"$local": "organization"},
                            }
                        },
                        "binding": {
                            "operator_ref": {"$local": "organization"},
                            "capacity": {"$param": "capacity"},
                        },
                    },
                },
                "small": {"extends": "standard", "defaults": {"capacity": 1}},
            },
        ),
    )
    monkeypatch.setenv("LIFEWORLD_CONTENT_PACKAGE_ROOT", str(root))
    return package


def test_pinned_derivation_expands_distinct_instances_without_source_mutation(registry):
    before = (registry / "world-overlay.json").read_bytes()
    rows = [
        dict(
            ref="organization://workshop@0.1.0",
            instance_id="east",
            template="standard",
            parameters={"name": "东街店"},
            bindings={},
        ),
        dict(
            ref="organization://workshop@0.1.0",
            instance_id="west",
            template="small",
            parameters={"name": "西街店"},
            bindings={},
        ),
    ]
    packages, refs = expand_instances(rows)
    assert [p.configuration["binding"]["capacity"] for p in packages] == [3, 1]
    assert (
        refs.get("instances.east.organization", "organization") == "east:organization"
    )
    assert (
        refs.get("instances.west.organization", "organization") == "west:organization"
    )
    assert (registry / "world-overlay.json").read_bytes() == before
    reverse, reverse_refs = expand_instances(list(reversed(rows)))
    assert [p.lock_dict() for p in reverse] == [p.lock_dict() for p in packages]
    assert reverse_refs.lock() == refs.lock()


def test_template_rejects_unknown_parameters_cycles_and_duplicate_instances(registry):
    row = dict(
        ref="organization://workshop@0.1.0",
        instance_id="east",
        template="standard",
        parameters={"name": "东店", "hidden_override": 1},
        bindings={},
    )
    with pytest.raises(ValueError):
        expand_instances([row])
    row["parameters"].pop("hidden_override")
    with pytest.raises(AppPackageError, match="duplicate organization instance"):
        expand_instances([row, row])
    data = json.loads((registry / "templates.json").read_text())
    data["templates"]["standard"]["extends"] = "small"
    write(registry / "templates.json", data)
    with pytest.raises(AppPackageError, match="cyclic template inheritance"):
        expand_instances([row])


def test_template_subject_facts_follow_instance_identity_and_ownership(registry):
    from lifeworld.task_package.initial_facts import bind_initial_facts

    path = registry / "templates.json"
    data = json.loads(path.read_text())
    facts = [dict(subject_ref={"$local": "organization"}, facts={
        "opening": dict(contract="stock", payload=dict(quantity={"$param": "capacity"})),
    })]
    data["templates"]["standard"]["body"]["subject_facts"] = facts
    write(path, data)
    original = path.read_bytes()
    installations = [dict(ref="organization://workshop@0.1.0", instance_id=key,
                          template=template, parameters=dict(name=key))
                     for key, template in [("east", "standard"), ("west", "small")]]
    packages, _ = expand_instances(installations)
    assert [p.component("initial_facts")[p.instance_id + ":organization"]["opening"]["payload"]
            for p in packages] == [dict(quantity=3), dict(quantity=1)]
    schema = dict(type="object", properties=dict(quantity=dict(type="integer")),
                  required=["quantity"], additionalProperties=False)
    def provider():
        return dict(instance_id="stockroom", initialization_contracts={
            "stock": dict(contributors=["organization"], input_schema=schema),
        }, initial_facts=[])
    selection = [dict(source=dict(kind="organization", ref="west:organization"),
                      fact="opening", provider="stockroom")]
    target = provider()
    ownership = {p.instance_id: {p.instance_id + ":organization"} for p in packages}
    bind_initial_facts(selection, [], [target], organizations=packages, ownership=ownership)
    assert target["initial_facts"][0]["source"]["instance_id"] == "west"
    assert target["initial_facts"][0]["payload"] == dict(quantity=1)
    assert path.read_bytes() == original
    with pytest.raises(AppPackageError, match="outside"):
        bind_initial_facts(selection, [], [provider()], organizations=packages,
                           ownership={"east": {"east:organization"}, "west": {"east:organization"}})
    data["templates"]["standard"]["body"]["subject_facts"] = facts * 2
    write(path, data)
    with pytest.raises(AppPackageError, match="duplicate initial fact subject"):
        expand_instances(installations)


def test_derived_template_cannot_add_privileged_operations(registry):
    data = json.loads((registry / "templates.json").read_text())
    data["templates"]["small"]["body"] = {
        "binding": {"resources": {"payment.authorize": ["*"]}}
    }
    write(registry / "templates.json", data)
    row = dict(
        ref="organization://workshop@0.1.0",
        instance_id="east",
        template="small",
        parameters={"name": "东店"},
        bindings={},
    )
    with pytest.raises(AppPackageError, match="adds operation authority"):
        expand_instances([row])
