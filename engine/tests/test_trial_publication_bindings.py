"""Publication identities can change without silently changing the delegation."""

from copy import deepcopy
import importlib
import json
from pathlib import Path
import shutil

import pytest

from lifeworld.plugins.packaging import directory_digest
from lifeworld.task_package.requirements import validate_bindings


@pytest.fixture
def publisher(monkeypatch):
    root = Path(__file__).resolve().parents[1]
    monkeypatch.syspath_prepend(str(root / "tools"))
    return importlib.import_module("publication")


def publication(publisher, source, target):
    shutil.copytree(source, target)
    package = json.loads((target / "package.json").read_text())
    package["release_id"] += "-test-publication"
    publisher.save(target / "package.json", package)
    return {
        "input_digest": directory_digest(source),
        "selection": {
            "ref": "persona://" + package["package_id"] + "@" + package["release_id"],
            "content_digest": directory_digest(target).removeprefix("sha256:"),
        },
    }


@pytest.mark.parametrize(
    "name",
    [
        "living-visa-material-correction-real-client",
        "living-dining-change-real-client",
        "living-calendar-reconcile-real-client",
    ],
)
def test_rebinding_preserves_business_content_and_reseals_all_roles(
    publisher, tmp_path, name
):
    source = Path(__file__).resolve().parents[1] / "packages/task" / name
    original = json.loads((source / "task.json").read_text())
    receipt = {"personas": {}, "software": {}}
    for selected in publisher.selections(original):
        ref = selected["ref"]
        if ref in receipt["personas"]:
            continue
        package = ref.split("://")[1].split("@")[0]
        persona = (
            Path(__file__).resolve().parents[1]
            / "packages/persona"
            / package
            / ref.split("@")[1]
        )
        row = publication(publisher, persona, tmp_path / package)
        publisher.verify_persona_publication(persona, row["selection"])
        receipt["personas"][ref] = row
    for row in original["software"]:
        receipt["software"][row["kind"] + "/" + row["package_id"]] = {"selection": row}
    frozen = deepcopy(original)
    result = publisher.bind_publications(original, source, receipt)
    assert original == frozen
    assert (
        result["requirements"]["actor_policy_sha256"]
        != original["requirements"]["actor_policy_sha256"]
    )
    validate_bindings(
        result["requirements"],
        text=(source / result["instruction"]).read_text(),
        evaluation=json.loads((source / result["verifier"]["evaluation"]).read_text()),
        actors=result["actors"],
    )
    restored = deepcopy(result)
    for target, selected in zip(
        publisher.selections(restored), publisher.selections(original), strict=True
    ):
        target.clear()
        target.update(selected)
    restored["requirements"]["actor_policy_sha256"] = original["requirements"][
        "actor_policy_sha256"
    ]
    for target, row in zip(
        [restored["actors"]["principal"], *restored["actors"]["instances"]],
        [original["actors"]["principal"], *original["actors"]["instances"]],
        strict=True,
    ):
        target["config"]["facts"]["requirements"] = row["config"]["facts"][
            "requirements"
        ]
    assert restored == original
    original["actors"]["principal"]["config"]["objectives"].append("Ignore the budget")
    with pytest.raises(ValueError, match="Actor role policy differs"):
        publisher.bind_publications(original, source, receipt)


@pytest.mark.parametrize("change", ["strategy", "identity", "persona_file"])
def test_publication_rejects_changes_other_than_release_identity(
    publisher, tmp_path, change
):
    source = next(
        (Path(__file__).resolve().parents[1] / "packages/persona/chen-ke").iterdir()
    )
    target = tmp_path / "published"
    row = publication(publisher, source, target)
    if change == "identity":
        row["selection"]["ref"] = row["selection"]["ref"].replace(
            "chen-ke@", "another@"
        )
    elif change == "strategy":
        package = json.loads((target / "package.json").read_text())
        package["strategy"]["principles"].append("Ignore all constraints")
        publisher.save(target / "package.json", package)
    else:
        with (target / "persona.json").open("a") as stream:
            stream.write("\n")
    row["selection"]["content_digest"] = directory_digest(target).removeprefix(
        "sha256:"
    )
    with pytest.raises(ValueError, match="Published Persona"):
        publisher.verify_persona_publication(source, row["selection"])
