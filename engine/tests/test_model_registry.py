"""Registry publication and bound consumers preserve existing model identities."""

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import os

import pytest

from lifeworld.model_service.admission import Admission, Ticket
from lifeworld.model_service.configuration import model_digest
from lifeworld.model_service.dump import write_json
from lifeworld.model_service.registry import (
    append_registry,
    bind_registry,
    initialize_registry,
    read_registry,
    registered_snapshot,
    registry_provenance,
    resolved_model,
)


def model(name, *, parallel=1):
    return {
        "model_name": name,
        "litellm_params": {
            "model": "custom_openai/" + name,
            "api_key": "os.environ/" + name.upper() + "_KEY",
            "max_parallel_requests": parallel,
        },
        "model_info": {"supported_endpoints": ["/v1/chat/completions"]},
    }


def receipt(row):
    return {
        "digest": model_digest(row),
        "protocols": ["openai"],
        "native_pdf": False,
        "unavailable_reason": None,
    }


@pytest.fixture
def registered(tmp_path):
    root, state = tmp_path / "registry", tmp_path / "gateway"
    state.mkdir()
    original = model("old")
    write_json(state / "models.json", [original])
    write_json(state / "availability.json", {"old": receipt(original)})
    write_json(
        state / "provenance.json",
        {"models": [{"model_name": "old", "digest": model_digest(original)}]},
    )
    initialize_registry(root, [original], {"old": receipt(original)})
    bind_registry(state, root)
    return root, state, original


def test_append_idempotency_cas_and_secret_free_snapshot(registered):
    root, state, old = registered
    old_bytes = (state / "models.json").read_bytes()
    new = model("new")
    result = append_registry(root, new, receipt(new), expected_revision=1)
    assert result["revision"] == 2
    assert append_registry(root, new, receipt(new), expected_revision=1) == result
    with pytest.raises(ValueError, match="revision"):
        another = model("later")
        append_registry(root, another, receipt(another), expected_revision=1)
    changed = deepcopy(old)
    changed["litellm_params"]["model"] = "custom_openai/changed"
    with pytest.raises(ValueError, match="immutable"):
        append_registry(root, changed, receipt(changed))
    assert (state / "models.json").read_bytes() == old_bytes
    assert (root / "current.json").stat().st_mode & 0o077 == 0
    assert registered_snapshot(state)["models"] == [old, new]


def test_concurrent_publication_has_one_revision_owner(registered):
    root, _, _ = registered

    def publish(name):
        row = model(name)
        try:
            return append_registry(root, row, receipt(row), expected_revision=1)[
                "revision"
            ]
        except ValueError:
            return "conflict"

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(publish, ["one", "two"]))
    assert sorted(results, key=str) == [2, "conflict"]
    assert len(read_registry(root)["models"]) == 2


def test_hot_added_alias_cannot_be_redefined_or_removed_after_observation(registered):
    root, state, _ = registered
    new = model("new")
    append_registry(root, new, receipt(new))
    registered_snapshot(state)
    malicious = read_registry(root)
    malicious["revision"] += 1
    malicious["models"][1]["litellm_params"]["model"] = "custom_openai/changed"
    malicious["availability"]["new"] = receipt(malicious["models"][1])
    write_json(root / "current.json", malicious)
    # Schema-valid file tampering must not relabel the already-loaded route.
    with pytest.raises(ValueError, match="change or remove"):
        registered_snapshot(state)


@pytest.mark.asyncio
async def test_admission_refresh_keeps_old_lease_and_checks_added_definition(
    registered,
):
    root, state, _ = registered
    owner = Admission({"old": 1}, registry_state=state)
    old = Ticket("old", False)
    await owner.acquire(old)
    new = model("new")
    append_registry(root, new, receipt(new))
    first = Ticket("new", False)
    await owner.acquire(first)
    assert owner.active == {"old": 1, "new": 1}
    await owner.release(first)
    malicious = read_registry(root)
    malicious["revision"] += 1
    malicious["models"][1]["litellm_params"]["model"] = "custom_openai/changed"
    malicious["availability"]["new"] = receipt(malicious["models"][1])
    later = model("later")
    malicious["models"].append(later)
    malicious["availability"]["later"] = receipt(later)
    write_json(root / "current.json", malicious)
    with pytest.raises(ValueError, match="change or remove"):
        await owner.acquire(Ticket("later", False))
    assert owner.active == {"old": 1, "new": 0}
    assert "later" not in owner.limits
    await owner.release(old)


def test_bound_dynamic_provenance_does_not_reinterpret_old_gateway(
    registered, tmp_path, monkeypatch
):
    root, state, _ = registered
    original = (state / "provenance.json").read_bytes()
    old = tmp_path / "historical"
    old.mkdir()
    legacy = model("historical")
    write_json(old / "models.json", [legacy])
    write_json(old / "provenance.json", {"frozen": "historical"})
    monkeypatch.setenv("LIFEWORLD_MODEL_REGISTRY_ROOT", str(root))
    new = model("new")
    append_registry(root, new, receipt(new))
    assert registry_provenance(old) == {"frozen": "historical"}
    assert registered_snapshot(old)["models"] == [legacy]
    dynamic = registry_provenance(state)
    assert dynamic["model_registry"]["revision"] == 2
    assert {m["model_name"] for m in dynamic["models"]} == {"old", "new"}
    assert (state / "provenance.json").read_bytes() == original


def test_new_credentials_are_private_copies_not_process_environment(
    registered, tmp_path, monkeypatch
):
    root, _, _ = registered
    path = tmp_path / "private.env"
    path.write_text("NEW_KEY=new-private-value\n")
    path.chmod(0o600)
    monkeypatch.setenv("LIFEWORLD_MODEL_CREDENTIAL_ENV", str(path))
    monkeypatch.delenv("NEW_KEY", raising=False)
    row = model("new")
    append_registry(root, row, receipt(row))
    private = resolved_model(row)
    assert private["litellm_params"]["api_key"] == "new-private-value"
    assert row["litellm_params"]["api_key"] == "os.environ/NEW_KEY"
    assert "NEW_KEY" not in os.environ
    assert "new-private-value" not in (root / "current.json").read_text()
    path.chmod(0o666)
    with pytest.raises(ValueError, match="private regular"):
        resolved_model(row)


@pytest.mark.parametrize("bad", ["digest", "unavailable", "missing_protocol"])
def test_unverified_alias_cannot_be_published(registered, bad):
    root, _, _ = registered
    row = model("new")
    checked = receipt(row)
    if bad == "digest":
        checked["digest"] = "wrong"
    elif bad == "unavailable":
        checked["unavailable_reason"] = "offline"
    else:
        checked["protocols"] = []
    before = (root / "current.json").read_bytes()
    with pytest.raises(ValueError, match="receipt"):
        append_registry(root, row, checked)
    assert (root / "current.json").read_bytes() == before
