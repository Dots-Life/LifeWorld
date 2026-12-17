"""Shared immutable datasets never enter Task Secrets or the agent environment."""

from dataclasses import replace
import hashlib
import json
import logging
import os
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from harbor.environments.lifeworld.dataset_mount import (
    DATASET_VERIFY_INIT,
    DatasetMountConfig,
    DatasetMountError,
    prepare_dataset_mount,
)
from harbor.environments.lifeworld.engine_runtime import (
    EnginePodFailedError,
    EngineRuntimeConfig,
    LifeWorldEngineRuntime,
)


def published(
    tmp_path,
    *,
    dataset_id="clinic",
    revision="r1",
    source_digest="a" * 64,
    content=b"DATASET_DATABASE_NEVER_IN_TASK_SECRET",
):
    root = tmp_path / "published"
    release = root / dataset_id / revision
    release.mkdir(parents=True)
    database = release / "data.sqlite"
    database.write_bytes(content)
    (release / "guide.txt").write_bytes(b"DATASET_ATTACHMENT_NEVER_IN_TASK_SECRET")
    manifest = {
        "schema_id": "lifeworld.dataset-artifact",
        "engine_version": "lifeworld-v2.7",
        "dataset_id": dataset_id,
        "revision": revision,
        "ref": f"dataset://{dataset_id}@{revision}",
        "source_digest": source_digest,
        "database": {
            "path": "data.sqlite",
            "sha256": hashlib.sha256(database.read_bytes()).hexdigest(),
        },
        "assets": {
            "guide": {
                "path": "guide.txt",
                "sha256": hashlib.sha256(
                    (release / "guide.txt").read_bytes()
                ).hexdigest(),
                "media_type": "text/plain",
            }
        },
        "tables": {},
        "dependencies": [],
    }
    manifest_path = release / "artifact.json"
    manifest_path.write_text(json.dumps(manifest, indent=2) + "\n")
    lock = {
        "ref": manifest["ref"],
        "source_digest": manifest["source_digest"],
        "artifact_digest": hashlib.sha256(manifest_path.read_bytes()).hexdigest(),
    }
    return root, release, lock


def runtime(tmp_path, *, with_dataset=True):
    root, release, lock = published(tmp_path)
    environment = tmp_path / "environment"
    task = environment / "lifeworld-engine" / "task.json"
    task.parent.mkdir(parents=True)
    task.write_text(
        json.dumps(
            {
                "schema_id": "lifeworld.task-package",
                "projection": "engine",
                "data_plan": {"datasets": [lock] if with_dataset else []},
            }
        )
    )
    config = EngineRuntimeConfig.from_kwargs(
        {
            "engine_task_artifact_root": str(
                tmp_path.parent / (tmp_path.name + "-artifacts")
            ),
            "engine_image": "engine:fixture",
            "engine_namespace": "tests",
            "engine_app_interfaces": {"clinic": ["gui"]},
            "engine_gui_apps": ["clinic"],
            "engine_gui_hosts": {"clinic": "clinic.cn"},
            "engine_task_files": ["lifeworld-engine"],
            "engine_dataset_root": str(root),
            "engine_env": {
                "LIFEWORLD_TASK_PACKAGE": "/task/lifeworld-engine",
                "LIFEWORLD_DATASET_ROOT": "/controller/path/must-not-enter-pod",
            },
        }
    )
    result = LifeWorldEngineRuntime(
        session_id="dataset-test",
        environment_dir=environment,
        config=config,
        logger=logging.getLogger("test"),
    )
    return result, root, release, lock, task


def _pod(engine):
    with engine.task_artifact() as artifact:
        return engine.build_pod(artifact)


def test_config_defaults_to_same_shared_path_and_allows_explicit_node_mapping(tmp_path):
    root = tmp_path / "published"
    config = DatasetMountConfig.from_kwargs({"engine_dataset_root": str(root)})
    assert config.controller_root == root and config.host_path == str(root)
    mapped = DatasetMountConfig.from_kwargs(
        {
            "engine_dataset_root": str(root),
            "engine_dataset_host_path": "/node/data/datasets",
        }
    )
    assert mapped.host_path == "/node/data/datasets" and mapped.controller_root == root
    assert DatasetMountConfig.from_kwargs({}) is None


@pytest.mark.parametrize(
    "kwargs",
    [
        {"engine_dataset_root": "relative"},
        {"engine_dataset_root": "/"},
        {"engine_dataset_root": "/root/../data"},
        {"engine_dataset_root": ""},
        {"engine_dataset_host_path": "/node/data"},
        {
            "engine_dataset_root": "/controller/data",
            "engine_dataset_host_path": "relative",
        },
    ],
)
def test_configuration_rejects_invalid_or_unpaired_roots(kwargs):
    with pytest.raises(DatasetMountError):
        DatasetMountConfig.from_kwargs(kwargs)
















def configure_bindings(engine, *, root=None, host_root=None, bindings=None):
    kwargs = {"engine_dataset_bindings": bindings or {}}
    if root is not None:
        kwargs["engine_dataset_root"] = str(root)
    if host_root is not None:
        kwargs["engine_dataset_host_path"] = host_root
    engine.config = replace(
        engine.config, dataset_mount=DatasetMountConfig.from_kwargs(kwargs)
    )


def test_bindings_config_supports_no_default_library_and_explicit_node_path(tmp_path):
    path = tmp_path / "sample"
    config = DatasetMountConfig.from_kwargs(
        {
            "engine_dataset_bindings": {
                "dataset://sample@r1": {"controller_path": str(path)}
            }
        }
    )
    assert config.controller_root is None and config.host_path is None
    binding = config.bindings[0]
    assert binding.controller_path == path and binding.host_path == str(path)
    mapped = DatasetMountConfig.from_kwargs(
        {
            "engine_dataset_bindings": {
                "dataset://sample@r1": {
                    "controller_path": str(path),
                    "host_path": "/node/samples/sample",
                }
            }
        }
    )
    assert mapped.bindings[0].host_path == "/node/samples/sample"


@pytest.mark.parametrize(
    "bindings",
    [
        None,
        [],
        "dataset://clinic@r1",
        {"not-a-ref": {"controller_path": "/sample"}},
        {"dataset://clinic@r1": "/sample"},
        {"dataset://clinic@r1": {}},
        {"dataset://clinic@r1": {"host_path": "/sample"}},
        {"dataset://clinic@r1": {"controller_path": "relative"}},
        {"dataset://clinic@r1": {"controller_path": "/"}},
        {"dataset://clinic@r1": {"controller_path": "/sample", "host_path": "../node"}},
        {"dataset://clinic@r1": {"controller_path": "/sample", "unexpected": True}},
    ],
)
def test_invalid_bindings_are_explicit_configuration_errors(bindings):
    with pytest.raises(DatasetMountError):
        DatasetMountConfig.from_kwargs({"engine_dataset_bindings": bindings})
















