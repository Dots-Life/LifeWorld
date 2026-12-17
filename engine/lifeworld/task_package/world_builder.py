"""Build a World from a resolved Task Package rather than a fixed App list."""

from __future__ import annotations

from contextlib import nullcontext
from datetime import datetime
from typing import Any

from ..apps.declarative import DeclarativeApp, DeclarativeRuntimeContext
from ..apps.package_schema import AppPackageError, AppRuntimeContext
from ..assembly import register_canonical_systems
from ..core.capability_evidence import (
    CapabilityEvidenceError,
    CapabilityEvidenceRegistry,
    foundation_capability_declaration,
)
from ..core.causality import CausalContractError
from ..core.clock import MODE_FROZEN, parse_world_datetime
from ..core.world import World
from ..simulation.causal_schedule import (
    build_external_driver_compiler_registry,
    compile_external_driver_plans,
)
from ..simulation.processes import ProcessDefinitionError
from ..simulation.scenario_premise import ScenarioPremiseError
from ..world_data.dynamics import merge_world_dynamics
from ..world_data.materializer import (
    finalize_world_build,
    materialize_world_data_plan,
)
from .compiler import ResolvedTaskPackage
from .environment import ResolvedEnvironment


def _epoch(value: Any) -> datetime:
    if not isinstance(value, str) or not value.strip():
        raise AppPackageError("resolved Task Package requires world.epoch")
    try:
        return parse_world_datetime(value, label="world epoch")
    except ValueError as exc:
        raise AppPackageError(str(exc)) from exc


class _WorldScenarioPremiseReferenceResolver:
    """Resolve high-level premise references through their authoritative owners."""

    def __init__(self, world: World) -> None:
        self._organizations = world.get_system("organizations")
        self._references = world.references
        try:
            self._capabilities = CapabilityEvidenceRegistry.from_dict(
                foundation_capability_declaration(),
                truth_registry=world.business_truth,
            )
        except CapabilityEvidenceError as exc:
            raise ScenarioPremiseError(
                f"capability registry is unavailable: {exc}"
            ) from exc

    def require_capability_ref(self, capability_ref: str) -> None:
        capability_id = capability_ref.removeprefix("capability:")
        if not capability_id or capability_ref == capability_id:
            raise ScenarioPremiseError(
                "capability references must use the capability namespace"
            )
        try:
            self._capabilities.require_capability_ref(capability_id)
        except CapabilityEvidenceError as exc:
            raise ScenarioPremiseError(str(exc)) from exc

    def require_business_record_ref(self, business_record_ref: str) -> None:
        prefix, separator, rest = business_record_ref.partition(":")
        kind, separator2, identifier = rest.partition(":")
        if (
            prefix != "business-record"
            or not separator
            or not separator2
            or not identifier
        ):
            raise ScenarioPremiseError("invalid business record reference")
        try:
            self._references.check(kind, identifier)
        except AppPackageError as exc:
            raise ScenarioPremiseError(str(exc)) from exc

    def require_organization_ref(self, organization_ref: str) -> None:
        if self._organizations.get(organization_ref) is None:
            raise ScenarioPremiseError(
                f"unknown organization reference: {organization_ref}"
            )


def build_environment_world(
    task: ResolvedEnvironment,
    *,
    mode: str = MODE_FROZEN,
    rate: float = 1.0,
    document_store: Any = None,
    restored_state: dict | None = None,
    stage_context=None,
    diagnostics_dir=None,
) -> World:
    from ..composition.values import digest
    from ..core.identifiers import identifier_scope
    from ..world_data.packs import world_data_source

    with (
        world_data_source(task.base_data_root),
        identifier_scope(digest(task.engine_projection())),
    ):
        return _build_environment_world(
            task,
            mode=mode,
            rate=rate,
            document_store=document_store,
            restored_state=restored_state,
            stage_context=stage_context,
            diagnostics_dir=diagnostics_dir,
        )


def _build_environment_world(
    task: ResolvedEnvironment,
    *,
    mode: str = MODE_FROZEN,
    rate: float = 1.0,
    document_store: Any = None,
    restored_state: dict | None = None,
    stage_context=None,
    diagnostics_dir=None,
) -> World:
    """Instantiate the selected Apps over one frozen, lineage-tracked dataset."""

    seed = int(task.world["seed"])
    timezone_name = str(task.desktop["timezone"]).strip()
    if not timezone_name:
        raise AppPackageError("resolved Task Package requires desktop.timezone")
    world = World(
        seed=seed,
        epoch=_epoch(
            task.opening["starts_at"] if task.opening else task.world.get("epoch")
        ),
        mode=MODE_FROZEN if task.opening else mode,
        timezone_name=timezone_name,
        rate=rate,
    )
    if diagnostics_dir is not None:
        from pathlib import Path

        world.kernel.incidents.directory = Path(diagnostics_dir)
    if document_store is not None:
        from lifeworld.personal_devices.service import PersonalDevices

        world.ctx.documents = document_store
        world.ctx.personal_devices = PersonalDevices(
            root=document_store.root.parent / "user-device-vault",
            documents=document_store,
            clock=world.clock,
        )
        if restored_state is None:
            world.ctx.personal_devices.register_user(task.persona.persona_id)
    world.ctx.current_user = task.persona.persona_id
    world.ctx.current_user_name = task.persona.name
    register_canonical_systems(world)
    from ..world_data.materializer import install_world_data_models

    install_world_data_models(world, task.world_data)
    if len(task.geography_packages) != 1:
        raise AppPackageError("Task must select exactly one Geography Package")
    geography_bundle = task.geography_packages[0].component("geography", required=True)
    assert geography_bundle is not None
    world.get_system("geography").install(geography_bundle)
    from ..composition.values import digest

    world.assembly_digest = digest(task.engine_projection())

    for installation in task.apps:
        package = installation.package
        if package.runtime.kind == "python":
            runtime_context = AppRuntimeContext(
                world.ctx,
                installation.permissions,
                installation.binding,
                service_requirements=package.service_requirements,
            )
            app = package.load_runtime_class()(runtime_context)
        elif package.runtime.kind == "declarative":
            from ..apps.kernel_protocol import KernelPort

            runtime_context = DeclarativeRuntimeContext(
                world.clock,
                KernelPort(
                    world.kernel,
                    installation.permissions,
                    task.persona.persona_id,
                    binding=installation.binding,
                ),
            )
            app = DeclarativeApp(runtime_context, package, installation.initial_state)
        else:
            raise AppPackageError(
                f"runtime {package.runtime.kind!r} is not available in the current Engine"
            )
        if app.app_id not in {package.source_app_id or package.app_id, package.app_id}:
            raise AppPackageError(
                f"runtime app_id mismatch: {app.app_id!r} != {package.app_id!r}"
            )
        app.app_id = package.app_id
        app.name = package.display_name
        app.package_version = package.version
        app._package_manifest = package
        app._permission_profile = installation.permissions
        app._organization_binding = dict(installation.binding)
        app.set_user(task.persona.persona_id)
        world.register_app(app)

    data_dynamics, data_layers = materialize_world_data_plan(
        world,
        task.world_data,
        task_id=task.assembly_id,
    )
    identity_system = world.get_system("identity")
    # Role contacts and people have distinct identifiers. Selecting a character
    # for a job links the real subject. Self-owned initial facts were composed
    # from the selected Persona; the role never imports a personal desktop.
    for member in task.actors["members"]:
        attributes = member["attributes"]
        subject_id = attributes["persona_id"]
        existing = identity_system.subjects.get(subject_id)
        if existing is not None:
            if (
                existing["kind"] != "person"
                or existing["name"] != attributes["persona_name"]
            ):
                raise AppPackageError(
                    f"Persona subject identity conflicts with world data: {subject_id}"
                )
        else:
            identity_system.add_subject(
                subject_id,
                attributes["persona_name"],
                "person",
                persona_ref=attributes["persona_ref"],
            )
    organization_system = world.get_system("organizations")
    for member in task.actors["members"]:
        attributes = member["attributes"]
        if attributes.get("organization_ref"):
            organization_system.bind_role_contact(
                attributes["organization_ref"],
                attributes["organization_role_id"],
                member["actor_id"],
                member["display_name"],
            )
    organization_system.validate_channels(check_installations=True)
    from ..datasets.runtime import install_datasets
    from ..world_data.materializer import has_declared_reference

    install_datasets(
        world,
        task.data_plan,
        authority_exists=lambda kind, reference: has_declared_reference(
            world, kind, reference
        ),
    )
    # Formal worlds select their complete models explicitly through data packs.
    if not any(
        kind == "base_pack"
        and declaration.get("schema_id") == "lifeworld.world-dynamics"
        for _, kind, declaration in data_dynamics
    ):
        raise AppPackageError(
            "base world data must explicitly declare world dynamics (empty processes are allowed)"
        )
    from ..world_data.models import MODEL_SCHEMAS

    missing_models = set(MODEL_SCHEMAS) - set(world.get_system("world_data").models)
    if missing_models:
        raise AppPackageError(
            f"base world data is missing mechanism models: {sorted(missing_models)}"
        )
    dynamics_layers = list(data_dynamics)
    merged_dynamics, dynamics_manifest = merge_world_dynamics(dynamics_layers)
    if (
        merged_dynamics.get("profiles", {}).get("mechanisms", {})
        != world.get_system("world_data").models
    ):
        raise AppPackageError(
            "mechanism parameters must come from the locked base data, not a silent overlay override"
        )
    simulation = world.get_system("simulation")
    simulation.configure(merged_dynamics)
    from ..package_runtime.plugin import load_plugin
    from ..plugins.runtime import initialize_plugins, install_plugins

    plugin_descriptors = []
    for descriptor in task.python_plugins:
        owning_app = next(
            (
                item
                for item in task.apps
                if item.package.app_id == descriptor["owner_app_id"]
            ),
            None,
        )
        plugin_descriptors.append(
            {
                "plugin": load_plugin(
                    descriptor["source_root"], descriptor["entrypoint"]
                ),
                "operation_permissions": owning_app.permissions if owning_app else None,
                "operation_binding": owning_app.binding if owning_app else None,
                "package_id": descriptor["package_id"],
                "instance_id": descriptor["instance_id"],
                "binding": descriptor["binding"],
                "record_schemas": descriptor["record_schemas"],
                "event_schemas": descriptor["event_schemas"],
                "service_exports": descriptor["service_exports"],
                "service_requirements": descriptor["service_requirements"],
                "initialize_after": descriptor["initialize_after"],
                "component_owner": descriptor["component_owner"],
                "initialization_contracts": descriptor["initialization_contracts"],
                "initial_facts": descriptor["initial_facts"],
            }
        )
    installed_plugins = (
        install_plugins(world, plugin_descriptors, initialize=False)
        if plugin_descriptors
        else []
    )
    # Resolve package capabilities before initialization can publish process triggers.
    world.get_system("organization_processes").configure(
        list(task.organization_processes)
    )
    if restored_state is None:
        initialize_plugins(installed_plugins)
        from ..opening.executor import execute_opening

        with (
            stage_context("opening-history")
            if stage_context and task.opening
            else nullcontext()
        ) as opening_progress:
            execute_opening(
                world, task.opening, actors=task.actors, progress=opening_progress
            )
    premise = task.world_data["task_overlay"].get("scenario_premise")
    if premise is not None:
        try:
            compilers = build_external_driver_compiler_registry(simulation.profiles)
            external_plan = compile_external_driver_plans(
                premise,
                seed=seed,
                world_epoch=world.clock.epoch,
                current_sec=world.clock.seconds(),
                reference_resolver=_WorldScenarioPremiseReferenceResolver(world),
                compilers=compilers,
                plan_registry=simulation.external_driver_plans,
                event_contracts=world.event_contracts,
            )
            simulation.install_external_driver_plan(external_plan)
        except (CausalContractError, ProcessDefinitionError) as exc:
            raise AppPackageError(
                f"Task scenario premise could not compile: {exc}"
            ) from exc

    # Actor schedules are relative to Agent handoff; private history never runs
    # LLM turns or consumes the Agent's interaction budget.
    from copy import deepcopy

    actor_declaration = deepcopy(task.actors)
    offset = world.clock.sec_of(_epoch(task.world["epoch"])) if task.opening else 0

    def shift_triggers(value):
        if isinstance(value, dict):
            if value.get("type") == "world_time" and "at_sec" in value:
                value["at_sec"] += offset
            for child in value.values():
                shift_triggers(child)
        elif isinstance(value, list):
            for child in value:
                shift_triggers(child)

    shift_triggers(actor_declaration)
    # Actor package actions bind to installed exports before any initializer runs.
    model_profiles = actor_declaration.get("model_profiles") or {}
    world.actor_runtime.configure_principal(
        actor_id=task.persona.persona_id,
        display_name=task.persona.name,
        area_refs=(task.persona.city,),
        config=actor_declaration["principal"],
        model_profile=model_profiles.get(task.persona.persona_id, ""),
    )
    world.actor_runtime.configure_declared(actor_declaration)
    deadline_at = (getattr(task, "agent_runtime", None) or {}).get(
        "world_deadline_at"
    )
    if deadline_at is not None:
        # I-18: the user's own follow-ups are capped by the world deadline.
        world.actor_runtime.world_deadline_sec = world.clock.sec_of(
            world.clock.parse_datetime(deadline_at)
        )
    from ..actors.requirements import bind_requirements

    if isinstance(task, ResolvedTaskPackage):
        bind_requirements(world.actor_runtime, task.requirements)

    if restored_state is not None:
        world.restore(restored_state)
    from ..composition.validation import validate_assembly
    from ..content.shared import collect_shared

    _, shared_entries = collect_shared(task.world_data["base_packs"])
    terms = {row["value"] for row in shared_entries if row["kind"] == "term"}
    world.references.register_kind("term", lambda value: value in terms)

    validate_assembly(world, task.assembly)
    if isinstance(task, ResolvedTaskPackage):
        from ..verifier.record_projection import capture_handoff, project_record_truths

        with stage_context("handoff-validation") if stage_context else nullcontext():
            if restored_state is None:
                capture_handoff(
                    world, task.verification_queries, task.persona.persona_id
                )
            else:
                project_record_truths(
                    world,
                    task.verification_queries,
                    task.persona.persona_id,
                    task.task_id,
                )
    finalize_world_build(
        world,
        task_id=task.assembly_id,
        plan_digest=task.world_data["content_digest"],
        data_layers=data_layers,
        dynamics_layers=dynamics_manifest,
        dynamics_declaration=merged_dynamics,
    )
    if task.opening:
        instant = world.clock.seconds()
        world.clock.mode = mode
        world.clock.rebase(instant)
        world.clock._started = mode != "wall"
    return world


def build_task_world(task: ResolvedTaskPackage, **kwargs) -> World:
    """The strict benchmark entry keeps its existing evaluation semantics."""
    if not isinstance(task, ResolvedTaskPackage):
        raise AppPackageError("build_task_world requires a declared Task Package")
    return build_environment_world(task, **kwargs)
