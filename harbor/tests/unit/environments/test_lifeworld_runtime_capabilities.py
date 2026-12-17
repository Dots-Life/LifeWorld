import json
from pathlib import Path

import pytest

from harbor.agents.base import BaseAgent
from harbor.environments.base import BaseEnvironment
from harbor.environments.lifeworld.runtime_capabilities import (
    APP_GUI,
    BUILD_MANIFEST_FILENAME,
    CAPABILITY_CATALOG_SCHEMA_ID,
    RUN_PLAN_FILENAME,
    SHARED_MODEL_SERVICE,
    RuntimeCapabilityError,
    RuntimeCapabilityProvider,
    _case_inventory,
    _json_digest,
    load_capability_catalog,
    load_task_runtime_contract,
    resolve_guest_working_directory,
    resolve_run_plan,
    write_run_plan,
)
from harbor.models.agent.context import AgentContext
from harbor.models.environment_type import EnvironmentType
from harbor.models.trial.config import (
    AgentConfig,
    EnvironmentConfig,
    TaskConfig,
    TrialConfig,
    VerifierConfig,
)
from harbor.trial.trial import Trial


class CapabilityAgent(BaseAgent):
    setup_calls = 0

    def supported_interfaces(self):
        return frozenset({"gui", "cli"})

    def bind_model_service(self, service):
        self.bound_model_service = service

    @staticmethod
    def name() -> str:
        return "capability-agent"

    def version(self) -> str:
        return "test"

    def runtime_capabilities(self) -> frozenset[str]:
        return frozenset(load_capability_catalog().capabilities)

    def model_service_config(self) -> dict[str, str]:
        return {
            "protocol": "test",
            "base_url": "https://model.invalid",
            "model": "test-model",
            "api_key": "never-persist-this-secret",
        }

    async def setup(self, environment: BaseEnvironment) -> None:
        type(self).setup_calls += 1

    async def run(
        self,
        instruction: str,
        environment: BaseEnvironment,
        context: AgentContext,
    ) -> None:
        pass


class MissingModelCapabilityAgent(CapabilityAgent):
    def runtime_capabilities(self) -> frozenset[str]:
        return super().runtime_capabilities() - {SHARED_MODEL_SERVICE}


class CapabilityEnvironment(BaseEnvironment):
    start_calls = 0

    @staticmethod
    def type() -> EnvironmentType:
        return EnvironmentType.DOCKER

    @property
    def is_mounted(self) -> bool:
        return True

    @property
    def supports_gpus(self) -> bool:
        return False

    @property
    def can_disable_internet(self) -> bool:
        return True

    def _validate_definition(self) -> None:
        pass

    def runtime_capability_catalog(self) -> str:
        return CAPABILITY_CATALOG_SCHEMA_ID

    def runtime_guest_user(self) -> str:
        return "user"

    def runtime_capabilities(self) -> frozenset[str]:
        return frozenset(load_capability_catalog().capabilities)

    def bind_world_model_services(self) -> None:
        self.world_models_bound = True

    async def start(self, force_build: bool) -> None:
        type(self).start_calls += 1

    async def stop(self, delete: bool) -> None:
        pass

    async def upload_file(self, source_path, target_path) -> None:
        pass

    async def upload_dir(self, source_dir, target_dir) -> None:
        pass

    async def download_file(self, source_path, target_path) -> None:
        pass

    async def download_dir(self, source_dir, target_dir) -> None:
        pass

    async def exec(self, command, cwd=None, env=None, timeout_sec=None):
        raise AssertionError("provider exec must not run during negotiation")


def _refresh_bundle_digest(task_root: Path) -> None:
    manifest_path = task_root / BUILD_MANIFEST_FILENAME
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["bundle_digest"] = _json_digest(_case_inventory(task_root))
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")


def _task_root(tmp_path: Path) -> Path:
    task_root = tmp_path / "task"
    task_root.mkdir()
    (task_root / "instruction.md").write_text("Use the visible computer.")
    (task_root / "task.toml").write_text(
        """schema_id = "1.1"

[task]
name = "lifeworld/f11-case"

[metadata]
lifeworld_task_id = "f11-case"
lifeworld_task_release_id = "f11-case"
lifeworld_task_version = "0.0"

[agent]
timeout_sec = 10
user = "user"

[verifier]
timeout_sec = 10

[environment]
allow_internet = false
"""
    )
    environment = task_root / "environment"
    environment.mkdir()
    (environment / "Dockerfile").write_text("FROM scratch\n")
    tests = task_root / "tests"
    tests.mkdir()
    test_script = tests / "test.sh"
    test_script.write_text("#!/bin/sh\nexit 0\n")
    test_script.chmod(0o755)

    agent_runtime = {
        "working_directory": "Documents",
        "allow_internet": False,
        "required_capabilities": [SHARED_MODEL_SERVICE],
    }
    app_interfaces = {"bank": ["gui"]}
    identity = {"task_id": "f11-case", "release_id": "f11-case", "version": "0.0"}
    composition_lock = {
        **identity,
        "agent_runtime": agent_runtime,
        "app_interfaces": app_interfaces,
        "apps": [{"app_id": "bank", "interfaces": ["gui"]}],
    }
    engine_root = environment / "lifeworld-engine"
    engine_root.mkdir()
    (engine_root / "task.json").write_text(
        json.dumps(
            {
                **identity,
                "app_interfaces": app_interfaces,
                "apps": composition_lock["apps"],
            }
        )
    )
    controller = {
        "schema_id": "lifeworld.cua-controller-runtime",
        "app_interfaces": app_interfaces,
        "agent_runtime": {
            "working_directory": "Documents",
            "allow_internet": False,
            "world_deadline_at": None,
        },
        "guest_runtime": {
            "user": "user",
            "home_directory": "/home/user",
            "working_directory": "/home/user/Documents",
        },
        "agent_filesystem": {
            "schema_id": "lifeworld.agent-filesystem",
            "base_pack": "cn-personal-desktop@2026-08",
            "entries": [],
        },
    }
    (task_root / ".lifeworld-controller.json").write_text(
        json.dumps(controller), encoding="utf-8"
    )
    manifest = {
        "schema_id": "lifeworld.harbor-case-build",
        **identity,
        "compiler": {
            "id": "lifeworld.task-package.compiler",
            "engine_version": "test",
        },
        "world": {"seed": 1, "epoch": "2026-09-01T08:30:00+08:00"},
        # Capabilities are declared per interface: what a trial needs depends on
        # which product surface it runs, so one flat list could only be right for
        # one of them.
        # app.gui is supplied by the interface, not by the Task: a gui trial must
        # expose exactly one product surface, so the contract requires it.
        "app_interfaces": app_interfaces,
        "interfaces": ["gui"],
        "required_runtime_capabilities": [
            name
            for name in load_capability_catalog().capabilities
            if name
            in {
                SHARED_MODEL_SERVICE,
                APP_GUI,
                "computer.cua",
                "computer.shell",
                "time.ordinary_sleep",
            }
        ],
        "source_digest": "sha256:" + "0" * 64,
        "composition_digest": _json_digest(composition_lock),
        "bundle_digest": "sha256:" + "0" * 64,
        "composition_lock": composition_lock,
    }
    (task_root / BUILD_MANIFEST_FILENAME).write_text(
        json.dumps(manifest), encoding="utf-8"
    )
    _refresh_bundle_digest(task_root)
    return task_root


def _trial_config(
    tmp_path: Path,
    task_root: Path,
    *,
    agent: type[CapabilityAgent] = CapabilityAgent,
) -> TrialConfig:
    return TrialConfig(
        task=TaskConfig(path=task_root),
        trial_name="f11-contract-trial",
        trials_dir=tmp_path / "trials",
        agent=AgentConfig(
            import_path=f"{agent.__module__}:{agent.__name__}",
            kwargs={"working_directory": "/home/user/Documents"},
        ),
        environment=EnvironmentConfig(
            import_path=(
                "tests.unit.environments.test_lifeworld_runtime_capabilities:"
                "CapabilityEnvironment"
            )
        ),
        verifier=VerifierConfig(disable=True),
    )


@pytest.mark.asyncio
async def test_missing_capability_fails_before_provider_start_or_agent_setup(
    tmp_path: Path,
) -> None:
    CapabilityEnvironment.start_calls = 0
    CapabilityAgent.setup_calls = 0
    task_root = _task_root(tmp_path)

    with pytest.raises(RuntimeCapabilityError) as captured:
        await Trial.create(
            _trial_config(
                tmp_path,
                task_root,
                agent=MissingModelCapabilityAgent,
            )
        )

    assert captured.value.code == "runtime_capability_unsatisfied"
    assert CapabilityEnvironment.start_calls == 0
    assert CapabilityAgent.setup_calls == 0
    assert not (tmp_path / "trials" / "f11-contract-trial" / RUN_PLAN_FILENAME).exists()


@pytest.mark.asyncio
async def test_successful_negotiation_publishes_minimal_immutable_run_plan(
    tmp_path: Path,
    monkeypatch,
) -> None:
    task_root = _task_root(tmp_path)
    monkeypatch.setattr(
        "harbor.environments.lifeworld.model_gateway.principal_service",
        lambda service, **kwargs: service,
    )
    trial = await Trial.create(_trial_config(tmp_path, task_root))
    try:
        run_plan_path = trial.trial_dir / RUN_PLAN_FILENAME
        value = json.loads(run_plan_path.read_text(encoding="utf-8"))
        assert value["schema_id"] == "lifeworld.run-plan"
        # The plan binds Task/interface needs plus mandatory live evidence.
        assert set(value["task"]["required_capabilities"]) == {
            SHARED_MODEL_SERVICE,
            APP_GUI,
            "computer.cua",
            "computer.shell",
            "time.ordinary_sleep",
            "trajectory.sync",
        }
        assert value["task"]["app_interfaces"] == {"bank": ["gui"]}
        assert {row["capability"] for row in value["bindings"]} == set(
            value["task"]["required_capabilities"]
        )
        serialized = json.dumps(value)
        assert "never-persist-this-secret" not in serialized
        assert "https://model.invalid" not in serialized
        original = run_plan_path.read_bytes()
        assert trial._run_plan is not None
        write_run_plan(
            run_plan_path,
            trial._run_plan,
            load_capability_catalog(),
        )
        assert run_plan_path.read_bytes() == original
        with pytest.raises(RuntimeCapabilityError) as captured:
            write_run_plan(
                run_plan_path,
                trial._run_plan,
                load_capability_catalog(),
                model_gateway={"different": "plan"},
            )
        assert captured.value.code == "runtime_contract_invalid"
        assert run_plan_path.read_bytes() == original
    finally:
        trial._close_logger_handler()


@pytest.mark.asyncio
async def test_local_input_snapshot_preserves_full_trial_validation(
    tmp_path, monkeypatch
):
    task_root = _task_root(tmp_path)
    monkeypatch.setenv("LIFEWORLD_TRIAL_SPOOL_ROOT", str(tmp_path / "local/trials"))
    monkeypatch.setattr(
        "harbor.environments.lifeworld.model_gateway.principal_service",
        lambda service, **kwargs: service,
    )
    config = _trial_config(tmp_path, task_root)
    trial = await Trial.create(config)
    try:
        local = trial._task.task_dir
        assert local.is_relative_to(tmp_path / "local/task-inputs")
        assert config.task.path == task_root
        assert trial._run_plan is not None
    finally:
        trial._close_logger_handler()
    (local / "instruction.md").write_text("changed cache contents")
    with pytest.raises(RuntimeCapabilityError, match="bundle_digest"):
        await Trial.create(config)


def test_agent_filesystem_unknown_shape_fails_closed(tmp_path: Path) -> None:
    task_root = _task_root(tmp_path)
    controller_path = task_root / ".lifeworld-controller.json"
    controller = json.loads(controller_path.read_text(encoding="utf-8"))
    controller["agent_filesystem"]["unknown"] = True
    controller_path.write_text(json.dumps(controller), encoding="utf-8")
    _refresh_bundle_digest(task_root)

    with pytest.raises(RuntimeCapabilityError) as captured:
        load_task_runtime_contract(
            task_root,
            task_name="lifeworld/f11-case",
            catalog=load_capability_catalog(),
        )

    assert captured.value.code == "runtime_contract_invalid"
    assert "agent_filesystem" in str(captured.value)


def test_malformed_provider_descriptor_has_owned_contract_error() -> None:
    with pytest.raises(RuntimeCapabilityError) as captured:
        RuntimeCapabilityProvider(
            role=" agent",
            implementation="test:Agent",
            capabilities={SHARED_MODEL_SERVICE},  # type: ignore[arg-type]
        )

    assert captured.value.code == "runtime_contract_invalid"


def test_guest_identity_binds_relative_contract_to_exact_absolute_workdir() -> None:
    assert (
        resolve_guest_working_directory("Documents/家庭事务", "user")
        == "/home/user/Documents/家庭事务"
    )

    for relative, guest_user in (
        ("/home/user/Documents", "user"),
        ("Documents/../Secrets", "user"),
        ("Documents", " user"),
        ("Documents", "user/other"),
    ):
        with pytest.raises(RuntimeCapabilityError) as captured:
            resolve_guest_working_directory(relative, guest_user)
        assert captured.value.code == "runtime_contract_invalid"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "working_directory", ["/home/user/Documents", "/home/user/Other", None]
)
async def test_manual_negotiation_binds_operator_shell_instead_of_placeholder_agent(
    tmp_path, working_directory
):
    task_root = _task_root(tmp_path)
    config = _trial_config(tmp_path, task_root)
    config.interaction.mode = "manual"
    config.interaction.shell_working_directory = working_directory
    config.agent = AgentConfig(name="oracle")
    config.environment.kwargs.update(
        {
            role + "_model_service": {
                "protocol": "anthropic",
                "base_url": "https://model.invalid",
                "model": "world-model",
            }
            for role in ("actor", "judge")
        }
    )
    if working_directory != "/home/user/Documents":
        with pytest.raises(
            RuntimeCapabilityError, match="working_directory is not bound"
        ):
            await Trial.create(config)
        return
    trial = await Trial.create(config)
    try:
        assert trial._run_plan is not None
        assert "working_directory" not in trial.config.agent.kwargs
        assert (trial.trial_dir / RUN_PLAN_FILENAME).is_file()
    finally:
        trial._close_logger_handler()


class GuiOnlyCapabilityAgent(CapabilityAgent):
    def supported_interfaces(self):
        return frozenset({"gui"})


class MissingProductCapabilityAgent(CapabilityAgent):
    def runtime_capabilities(self):
        return super().runtime_capabilities() - {"app.mcp"}


def _mixed_task_root(tmp_path):
    root = _task_root(tmp_path)
    mapping = {"bank": ["gui"], "shop": ["cli"]}
    manifest_path = root / BUILD_MANIFEST_FILENAME
    manifest = json.loads(manifest_path.read_text())
    manifest["app_interfaces"] = mapping
    manifest["interfaces"] = ["gui", "cli"]
    required = set(manifest["required_runtime_capabilities"]) | {"app.mcp"}
    manifest["required_runtime_capabilities"] = [
        name for name in load_capability_catalog().capabilities if name in required
    ]
    lock = manifest["composition_lock"]
    lock["app_interfaces"] = mapping
    lock["apps"] = [
        {"app_id": key, "interfaces": value} for key, value in mapping.items()
    ]
    manifest["composition_digest"] = _json_digest(lock)
    manifest_path.write_text(json.dumps(manifest))
    controller_path = root / ".lifeworld-controller.json"
    controller = json.loads(controller_path.read_text())
    controller["app_interfaces"] = mapping
    controller_path.write_text(json.dumps(controller))
    engine_path = root / "environment/lifeworld-engine/task.json"
    engine = json.loads(engine_path.read_text())
    engine["app_interfaces"] = mapping
    engine["apps"] = lock["apps"]
    engine_path.write_text(json.dumps(engine))
    _refresh_bundle_digest(root)
    return root


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "agent,code",
    [
        (GuiOnlyCapabilityAgent, "runtime_contract_invalid"),
        (MissingProductCapabilityAgent, "runtime_capability_unsatisfied"),
    ],
)
async def test_mixed_trial_refuses_uncertified_or_incomplete_agents_before_start(
    tmp_path, agent, code
):
    CapabilityEnvironment.start_calls = 0
    root = _mixed_task_root(tmp_path)
    with pytest.raises(RuntimeCapabilityError) as error:
        await Trial.create(_trial_config(tmp_path, root, agent=agent))
    assert error.value.code == code
    assert CapabilityEnvironment.start_calls == 0


@pytest.mark.asyncio
async def test_mixed_trial_passes_derived_interface_to_model_gateway_and_run_plan(
    tmp_path, monkeypatch
):
    root = _mixed_task_root(tmp_path)
    observed = []

    def principal(service, **kwargs):
        observed.append(kwargs["interface"])
        return service

    monkeypatch.setattr(
        "harbor.environments.lifeworld.model_gateway.principal_service", principal
    )
    trial = await Trial.create(_trial_config(tmp_path, root))
    try:
        assert observed == ["mixed"]
        assert trial._run_plan.interfaces == ("gui", "cli")
        assert trial._run_plan.app_interfaces == {"bank": ("gui",), "shop": ("cli",)}
    finally:
        trial._close_logger_handler()


@pytest.mark.asyncio
@pytest.mark.parametrize("declare_model", [False, True])
async def test_llm_verifier_requires_model_binding_even_without_dialog(
    tmp_path, monkeypatch, declare_model
):
    root = _mixed_task_root(tmp_path)
    verifier = root / "verifier"
    verifier.mkdir()
    (verifier / "task.json").write_text(
        json.dumps(
            {
                "schema_id": "lifeworld.task-package",
                "projection": "verifier",
                "evaluation": {
                    "evaluation": {"components": [{"items": [{"method": "llm_judge"}]}]}
                },
            }
        )
    )
    manifest_path = root / BUILD_MANIFEST_FILENAME
    manifest = json.loads(manifest_path.read_text())
    if not declare_model:
        manifest["composition_lock"]["agent_runtime"]["required_capabilities"].remove(
            SHARED_MODEL_SERVICE
        )
        manifest["required_runtime_capabilities"].remove(SHARED_MODEL_SERVICE)
        manifest["composition_digest"] = _json_digest(manifest["composition_lock"])
        manifest_path.write_text(json.dumps(manifest))
    _refresh_bundle_digest(root)
    config = _trial_config(tmp_path, root)
    config.verifier.disable = False
    monkeypatch.setattr(
        "harbor.environments.lifeworld.model_gateway.principal_service",
        lambda service, **kwargs: service,
    )
    bound = []
    original = CapabilityEnvironment.bind_world_model_services

    def bind(environment):
        bound.append(True)
        original(environment)

    monkeypatch.setattr(CapabilityEnvironment, "bind_world_model_services", bind)
    CapabilityEnvironment.start_calls = 0
    if not declare_model:
        with pytest.raises(
            RuntimeCapabilityError, match="llm_judge.*model.service.shared"
        ):
            await Trial.create(config)
        assert not bound
        assert CapabilityEnvironment.start_calls == 0
        # An explicitly unscored preview does not invoke the LLM verifier.
        config.verifier.disable = True
        trial = await Trial.create(config)
        trial._close_logger_handler()
        assert not bound
    else:
        trial = await Trial.create(config)
        try:
            assert trial._run_plan.is_bound(SHARED_MODEL_SERVICE)
            assert not trial._run_plan.is_bound("user.ask.sync")
            assert bound == [True]
        finally:
            trial._close_logger_handler()


@pytest.mark.parametrize(
    "timeout_sec", [60, 18000, 21600, 0, -1, True, None, "18000", 1.5]
)
def test_task_execution_budget_passes_closed_runtime_contract(tmp_path, timeout_sec):
    task_root = _task_root(tmp_path)
    path = task_root / BUILD_MANIFEST_FILENAME
    manifest = json.loads(path.read_text())
    manifest["composition_lock"]["agent_runtime"]["timeout_sec"] = timeout_sec
    manifest["composition_digest"] = _json_digest(manifest["composition_lock"])
    path.write_text(json.dumps(manifest))
    _refresh_bundle_digest(task_root)
    if type(timeout_sec) is int and timeout_sec > 0:
        contract = load_task_runtime_contract(
            task_root, task_name="lifeworld/f11-case", catalog=load_capability_catalog()
        )
        assert contract.agent_runtime["timeout_sec"] == timeout_sec
    else:
        with pytest.raises(RuntimeCapabilityError, match="timeout_sec"):
            load_task_runtime_contract(
                task_root,
                task_name="lifeworld/f11-case",
                catalog=load_capability_catalog(),
            )


def test_current_manifest_accepts_chinese_task_group_and_independent_release(tmp_path):
    root = _task_root(tmp_path)
    identity = {
        "task_id": "答案-银行流水翻译与文印交付",
        "release_id": "exam-bank-printing-answer",
        "version": "0.0",
    }
    path = root / BUILD_MANIFEST_FILENAME
    manifest = json.loads(path.read_text())
    manifest.update(identity)
    manifest["composition_lock"].update(identity)
    manifest["composition_digest"] = _json_digest(manifest["composition_lock"])
    path.write_text(json.dumps(manifest))
    engine_path = root / "environment/lifeworld-engine/task.json"
    engine = json.loads(engine_path.read_text())
    engine.update(identity)
    engine_path.write_text(json.dumps(engine))
    _refresh_bundle_digest(root)
    contract = load_task_runtime_contract(
        root,
        task_name="lifeworld/" + identity["release_id"],
        catalog=load_capability_catalog(),
    )
    assert (contract.task_id, contract.release_id, contract.version) == tuple(
        identity.values()
    )
    with pytest.raises(RuntimeCapabilityError, match="identity does not match"):
        load_task_runtime_contract(
            root,
            task_name="lifeworld/" + identity["task_id"],
            catalog=load_capability_catalog(),
        )


@pytest.mark.parametrize(
    "mutation",
    [
        "missing_release",
        "missing_version",
        "unexpected_field",
        "wrong_lock_version",
        "wrong_engine_release",
    ],
)
def test_release_identity_remains_closed_and_bound_to_sealed_inputs(tmp_path, mutation):
    root = _task_root(tmp_path)
    path = root / BUILD_MANIFEST_FILENAME
    manifest = json.loads(path.read_text())
    if mutation == "missing_release":
        del manifest["release_id"]
    elif mutation == "missing_version":
        del manifest["version"]
    elif mutation == "unexpected_field":
        manifest["unknown"] = True
    elif mutation == "wrong_lock_version":
        manifest["composition_lock"]["version"] = "0.1"
        manifest["composition_digest"] = _json_digest(manifest["composition_lock"])
    else:
        engine_path = root / "environment/lifeworld-engine/task.json"
        engine = json.loads(engine_path.read_text())
        engine["release_id"] = "another-package"
        engine_path.write_text(json.dumps(engine))
    path.write_text(json.dumps(manifest))
    _refresh_bundle_digest(root)
    with pytest.raises(RuntimeCapabilityError):
        load_task_runtime_contract(
            root, task_name="lifeworld/f11-case", catalog=load_capability_catalog()
        )


def test_world_catalog_orders_native_ask_input_and_trajectory():
    # World corpus order is normative for compiler-produced subsets. A task
    # using both mechanisms must negotiate before any provider is acquired.
    subset = (
        "user.ask.sync",
        "user.input.native",
        "trajectory.sync",
    )
    catalog = load_capability_catalog()
    assert tuple(name for name in catalog.capabilities if name in subset) == subset


@pytest.mark.asyncio
async def test_live_evidence_is_required_even_without_task_opt_in(tmp_path):
    task_root = _task_root(tmp_path)
    catalog = load_capability_catalog()
    contract = load_task_runtime_contract(
        task_root, task_name="lifeworld/f11-case", catalog=catalog
    )
    assert "trajectory.sync" not in contract.required_capabilities
    providers = (
        RuntimeCapabilityProvider(
            "agent", "fixture", frozenset(catalog.capabilities) - {"trajectory.sync"}
        ),
        RuntimeCapabilityProvider(
            "controller", "fixture", frozenset(catalog.capabilities)
        ),
        RuntimeCapabilityProvider(
            "environment", "fixture", frozenset(catalog.capabilities)
        ),
    )
    with pytest.raises(RuntimeCapabilityError, match="trajectory.sync"):
        resolve_run_plan(
            contract,
            providers,
            catalog,
            controller_requirements=frozenset({"trajectory.sync"}),
        )


@pytest.mark.parametrize("bound", [True, False])
@pytest.mark.parametrize("native_only", [True, False])
def test_native_software_is_bound_to_the_composition_lock(tmp_path, bound, native_only):
    root = _task_root(tmp_path)
    row = {
        "package_id": "ffmpeg",
        "release_id": "ubuntu22.04-4.4.2",
        "version": "4.4.2",
        "manifest_sha256": "a" * 64,
        "commands": {"ffmpeg": "/usr/bin/ffmpeg", "ffprobe": "/usr/bin/ffprobe"},
    }
    controller_path = root / ".lifeworld-controller.json"
    controller = json.loads(controller_path.read_text())
    controller["native_software"] = [row]
    if native_only:
        controller["app_interfaces"] = {}
    controller_path.write_text(json.dumps(controller))
    path = root / BUILD_MANIFEST_FILENAME
    manifest = json.loads(path.read_text())
    manifest["interfaces"] = ["gui", "cli"]
    required = set(manifest["required_runtime_capabilities"]) | {"app.mcp"}
    if native_only:
        manifest["interfaces"] = ["cli"]
        manifest["app_interfaces"] = {}
        manifest["composition_lock"]["app_interfaces"] = {}
        manifest["composition_lock"]["apps"] = []
        required -= {"app.gui", "computer.cua"}
        engine_path = root / "environment/lifeworld-engine/task.json"
        engine = json.loads(engine_path.read_text())
        engine.update(apps=[], app_interfaces={})
        engine_path.write_text(json.dumps(engine))
        manifest["composition_digest"] = _json_digest(manifest["composition_lock"])
    manifest["required_runtime_capabilities"] = [
        name for name in load_capability_catalog().capabilities if name in required
    ]
    path.write_text(json.dumps(manifest))
    if bound:
        path = root / BUILD_MANIFEST_FILENAME
        manifest = json.loads(path.read_text())
        manifest["composition_lock"]["native_software"] = [row]
        manifest["composition_digest"] = _json_digest(manifest["composition_lock"])
        path.write_text(json.dumps(manifest))
    _refresh_bundle_digest(root)
    if bound:
        contract = load_task_runtime_contract(
            root, task_name="lifeworld/f11-case", catalog=load_capability_catalog()
        )
        assert contract.native_software == (row,)
        if native_only:
            assert contract.interfaces == ("cli",)
            assert not contract.app_interfaces
    else:
        with pytest.raises(
            RuntimeCapabilityError, match="not bound to composition_lock"
        ):
            load_task_runtime_contract(
                root, task_name="lifeworld/f11-case", catalog=load_capability_catalog()
            )


@pytest.mark.parametrize(
    "budget,multiplier,cap,expected",
    [(43200, 1, None, 43200), (86400, 2, None, 172800),
     (3600, 2, None, 7200), (43200, 1, 36000, 36000)],
)
async def test_lifeworld_execution_respects_explicit_trial_budget(
    tmp_path, monkeypatch, budget, multiplier, cap, expected
):
    from harbor.environments.lifeworld.environment import LifeWorldCuaEnvironment

    monkeypatch.setattr(
        CapabilityEnvironment,
        "execution_wall_timeout_sec",
        LifeWorldCuaEnvironment.execution_wall_timeout_sec,
    )
    monkeypatch.setattr(
        "harbor.environments.lifeworld.model_gateway.principal_service",
        lambda service, **kwargs: service,
    )
    config = _trial_config(tmp_path, _task_root(tmp_path))
    config.agent.override_timeout_sec = budget
    config.agent.max_timeout_sec = cap
    config.agent_timeout_multiplier = multiplier
    trial = await Trial.create(config)
    try:
        assert trial._agent_timeout_sec == expected
    finally:
        trial._close_logger_handler()


@pytest.mark.parametrize(
    "deadline,valid",
    [
        ("2026-10-12T12:00:00+08:00", True),
        (None, True),
        ("2026-10-12T12:00:00", False),
        ("2026-02-30T12:00:00Z", False),
    ],
)
def test_world_deadline_is_bound_to_the_private_controller(tmp_path, deadline, valid):
    root = _task_root(tmp_path)
    manifest_path = root / BUILD_MANIFEST_FILENAME
    controller_path = root / ".lifeworld-controller.json"
    manifest = json.loads(manifest_path.read_text())
    manifest["composition_lock"]["agent_runtime"]["world_deadline_at"] = deadline
    manifest["composition_digest"] = _json_digest(manifest["composition_lock"])
    controller = json.loads(controller_path.read_text())
    controller["agent_runtime"]["world_deadline_at"] = deadline
    controller_path.write_text(json.dumps(controller))
    manifest_path.write_text(json.dumps(manifest))
    _refresh_bundle_digest(root)
    if valid:
        contract = load_task_runtime_contract(
            root, task_name="lifeworld/f11-case", catalog=load_capability_catalog()
        )
        assert contract.agent_runtime["world_deadline_at"] == deadline
        controller["agent_runtime"]["world_deadline_at"] = "2026-11-13T18:00:00+08:00"
        controller_path.write_text(json.dumps(controller))
        _refresh_bundle_digest(root)
        with pytest.raises(RuntimeCapabilityError, match="bound to composition_lock"):
            load_task_runtime_contract(
                root, task_name="lifeworld/f11-case", catalog=load_capability_catalog()
            )
    else:
        with pytest.raises(RuntimeCapabilityError, match="world_deadline_at"):
            load_task_runtime_contract(
                root, task_name="lifeworld/f11-case", catalog=load_capability_catalog()
            )


@pytest.mark.parametrize(
    "lock,controller_value,valid",
    [
        (None, None, True),  # historical build: no field anywhere
        ("quiescence", "quiescence", True),
        ("marker", "marker", True),
        ("quiescence", None, False),  # controller must be bound to the lock
        (None, "quiescence", False),
        ("eventually", "eventually", False),
    ],
)
def test_i17_completion_is_optional_and_bound_to_the_controller(
    tmp_path, lock, controller_value, valid
):
    root = _task_root(tmp_path)
    manifest_path = root / BUILD_MANIFEST_FILENAME
    controller_path = root / ".lifeworld-controller.json"
    manifest = json.loads(manifest_path.read_text())
    controller = json.loads(controller_path.read_text())
    if lock is not None:
        manifest["composition_lock"]["agent_runtime"]["completion"] = lock
    if controller_value is not None:
        controller["agent_runtime"]["completion"] = controller_value
    manifest["composition_digest"] = _json_digest(manifest["composition_lock"])
    controller_path.write_text(json.dumps(controller))
    manifest_path.write_text(json.dumps(manifest))
    _refresh_bundle_digest(root)
    load = lambda: load_task_runtime_contract(  # noqa: E731
        root, task_name="lifeworld/f11-case", catalog=load_capability_catalog()
    )
    if valid:
        contract = load()
        assert contract.agent_runtime.get("completion") == lock
    else:
        with pytest.raises(RuntimeCapabilityError):
            load()
